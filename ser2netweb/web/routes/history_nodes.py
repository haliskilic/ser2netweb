"""The traffic history of every node, read through this one (#204, ser2netweb/history/):
a line of another node's History tab, its sessions, events and downloads, the History
overview (every line of every node) and a session search across the nodes.

Nodes (`{node}` in the paths): this node and the LAN cluster's nodes by their node id
(instance_id), the remote nodes of Fleet updates by `fleet:<id>` (FleetNode.id). Each is
read over its own transport, and where it is read decides who sees what:

  * this node: routes/history.py's calls themselves;
  * a cluster node (while the cluster is on): signed cluster requests to the node that
    owns the line (POST /api/cluster/history, signed only - never the raw key), which carry
    the acting user, their role and a token's History: read scope (the audit log's
    "cluster-peer:NODE/USER"); that node applies its role rules to them (a viewer: no
    content) and audits the downloads; its answers are signed, and a download comes as a
    signed stream (engine/cluster.py STREAM_TYPE: each frame signed) that this node passes
    on a frame at a time once its signature is right; a frame wrongly signed, an answer cut
    off before its end frame or a broken connection ends the download passed on by raising
    (the response is aborted, never ended as complete). These requests take a few of the
    threads all peer requests share (routes/history.py PEER_READS), USER_READS at a time
    for one caller: past that a read here is 429, as one of this node's own lines is;
  * a remote node: its REST API with the token Fleet updates keeps for it, over its pinned
    certificate (updates/fleetnet.py); its history is read only with a token that has the
    scope History: read there (a token without scopes, of 3.5 or pasted, does not), and a
    download is passed on as it comes (a broken connection aborts it the same way). The
    acting user goes with each request as X-Ser2net-Acting-User (that node's audit log
    names them as this node's claim).

Either way this node applies its own user's role too: a viewer here gets no content (an
event's bytes, a search in them, a download that holds them) even where the token could
read it; a node older than 3.6.0 answers "history needs 3.6 on <node>"; open-access
visitors (no login) see this node's history only; only admins see the other nodes'
addresses, versions and errors (the Fleet updates page's inventory). A download through
this node is in its audit log too (history_export / api_history_export, with the node);
at most RELAY_MAX run through it at a time, on threads of their own - with the chain checks
of other nodes' lines, whose answers come the same way: with keep-alives for as long as the
check takes (node_verify).

Calls (each twice, as routes/history.py's: REST /api/v1/history/..., web UI /api/history/...):
  GET .../overview         every node: its state and lines (used, limit, coverage, chain,
                           the last archive upload where archive destinations have one,
                           deleted lines marked); ?nodes=local: this node only
  GET .../search           sessions across the nodes (metadata only): user, address, kind,
                           from, to, line, limit, nodes (all / local / node ids)
  GET .../nodes/{node}                the node's lines
  GET .../nodes/{node}/{key}          one line
  GET .../nodes/{node}/{key}/sessions | events | export | verify   as routes/history.py's
Pages: GET /history (the overview), GET /history/nodes/{node}/{key} (a line's History tab).
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import heapq
import json
import re
import secrets
import threading
import time
import urllib.parse
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Iterator, Optional

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from ...config import ROLE_RANK, ROLES, history_key_kind, node_label
from ...engine import cluster as _cluster
from ...history import export as hx
from ...history.budget import tick
from ...i18n import _
from ... import i18n
from . import history as H
from .common import Ctx, client_ip, plain_text

if TYPE_CHECKING:
    from ...state import AppState

PEER_PATH = "/api/cluster/history"     # the peer-facing call (routes/cluster.py)
HISTORY_CAP = "history"                # a cluster node's cap: it answers PEER_PATH (3.6.0)
FEATURE = "history-fleet"              # a remote node's API feature: its history is read
#                                        through other nodes (/api/v1/history/nodes/self/...)
OPS = ("lines", "line", "sessions", "events", "export", "verify", "search")
ROLE_FIELD, SCOPE_FIELD = "_actor_role", "_actor_scope"
LANG_FIELD = "_lang"                   # the asking page's language: what a call is refused
#                                        with is said in it (none, or "en": English)
METHOD_FIELD = "_method"               # "HEAD": an export's headers only (node_head)
STREAM_FIELD = "_stream"               # "1": a chain check's answer as a stream (node_verify)
PEER_TIMEOUT_S = 15.0                  # a cluster node's answer (a search reads <= 3 s)
TURN_WAIT_S = 30.0                     # a request of a call over every node, or of a download
#                                        or check let in already, waits so long for a place
#                                        (routes/history.py PEER_READS)
QUERY_MAX = 4096                       # the query passed on, at most
REMOTE_REPLY_MAX = 8 * 1024 * 1024     # a remote node's history answer, at most
# a JSON answer to a cluster node, at most (what it takes: engine/cluster.py
# MAX_REPLY_BYTES, less the envelope); a larger one is refused here (413), not sent
PEER_REPLY_MAX = _cluster.MAX_REPLY_BYTES - 1024
SEARCH_DEFAULT, SEARCH_MAX = 100, 1000
SEARCH_BUDGET_S = 3.0                  # a node's session search reads this long, at most
SEARCH_TURN_S = 0.1                    # ... a line's turn in it: then the next line's
RELAY_MAX = 8                          # downloads (and chain checks) of other nodes through
#                                        this one at a time
RELAY_PER_CALLER = 3                   # ... of them for one user or token
VERIFY_REPLY_MAX = 1024 * 1024         # a chain check's answer, at most
ACTING_ENCODED_MAX = 600               # X-Ser2net-Acting-User as sent (percent-encoded)
FRAMED_HEADER = "X-Ser2net-Stream-Nonce"  # a remote node's download, framed with keep-alives
_NONCE = re.compile(r"[0-9a-f]{32,64}")
# what of an event a viewer sees (as of this node's own: routes/history.py _Brief): all else
# is the traffic, or tells of it (meta: a gateway's unit and transaction, a point's name)
EVENT_KEYS_NO_CONTENT = frozenset({"no", "ts", "type", "sid", "dir", "len", "result",
                                   "attrs"})
# another node's refusals passed on as they are (any other failure of it: 502)
_PASSED_ON = frozenset({400, 403, 404, 413, 429, 501, 507})
_NODE = re.compile(r"(?:fleet:)?[A-Za-z0-9_.-]{1,64}")


# ---------------------------------------------------------------------------- the nodes
@dataclass
class Node:
    """A node whose history may be read through this one."""
    id: str                     # the {node} of the paths
    name: str
    kind: str                   # self | peer | remote
    addr: str = ""
    url: str = ""               # where its own web UI is
    version: str = ""
    status: str = "ok"          # ok | old | unreachable | forbidden | busy | error
    detail: str = ""
    target: Optional[dict] = None    # a cluster node: its fetch target
    fleet: Any = None                # a remote node: its config.FleetNode

    def called(self, full: bool) -> str:
        """Its name for a user: a cluster node known by its address only (one added by hand
        that has not said its name yet) has none for those who don't see the addresses."""
        if full or self.kind != "peer" or self.name != self.addr:
            return self.name
        return _("cluster node")

    def view(self, full: bool = True) -> dict[str, Any]:
        """The node as the overview and the search answer it: `full` for an admin (its
        address, web UI, version and why it can't be read: the inventory the Fleet updates
        page shows admins only); else its id, name, kind and state (this node's in full)."""
        out = {"node": self.id, "name": self.called(full), "kind": self.kind,
               "addr": self.addr, "url": self.url, "version": self.version,
               "status": self.status, "detail": self.detail}
        if not full and self.kind != "self":
            out.update(addr="", url="", version="", detail="")
        return out


def old_text(name: str) -> str:
    """What a node too old for this says (English: the REST API's; the pages translate)."""
    return f"history needs 3.6 on {name}"


def _old_said(name: str) -> str:
    """old_text in the caller's language (a page's call; the REST API's is English)."""
    return _("history needs 3.6 on {0}").format(name)


def _self_node(state: AppState) -> Node:
    from ... import __version__

    ip, port, scheme = state.cluster.advertised()
    return Node(id=state.config.instance_id, name=node_label(state.config.admin_ui),
                kind="self", addr=_cluster.peer_addr(ip, port), version=__version__)


async def all_nodes(state: AppState, who: H.Who) -> list[Node]:
    """This node, the cluster's nodes (while the cluster is on) and the remote nodes, each
    once (a node reached two ways is listed the first way that works); an open-access
    visitor (no login) this node only."""
    me = _self_node(state)
    nodes = [me]
    if who_anonymous(who):
        return nodes
    at = {me.id: 0}   # a node's id -> its place in the list

    def add(node: Node, nid: str) -> None:
        i = at.get(nid) if nid else None
        if i is None:
            if nid:
                at[nid] = len(nodes)
            nodes.append(node)
        elif nodes[i].status == "unreachable" and node.status != "unreachable":
            nodes[i] = node
    if state.config.cluster.active:
        targets = state.cluster.all_targets()
        payloads = await asyncio.gather(*[state.cluster.fetch_peer(t) for t in targets]) \
            if targets else []
        for t, data in zip(targets, payloads, strict=True):
            node = _peer_node(state, t, data)
            add(node, node.id)
    fleet_nodes = list(state.config.fleet.nodes)
    looks = await asyncio.gather(*[state.fleet.look(n, fresh=False) for n in fleet_nodes]) \
        if fleet_nodes else []
    for fn, seen_now in zip(fleet_nodes, looks, strict=True):
        add(_remote_node(fn, seen_now), (seen_now.get("info") or {}).get("id") or "")
    return nodes


# what the cluster nodes added by hand said they are when they last answered here: (id, name)
# by address. No beacon names one, so without this a node that is down would be no node: not
# listed, and its lines' pages "no such node"
_MET: "weakref.WeakKeyDictionary[Any, dict[tuple, tuple[str, str]]]" = \
    weakref.WeakKeyDictionary()


def _met(state: AppState, t: dict) -> tuple[str, str]:
    """(id, name) of a cluster target as far as this node knows without asking it: its
    beacon's; one added by hand as it last answered here, else the id its signed answers
    gave for the cluster panel (engine/cluster.py's link to it). "": not known."""
    key = _cluster._target_key(t)
    nid, name = (_MET.get(state) or {}).get(key, ("", ""))
    if not nid and (link := state.cluster._links.get(key)) is not None:
        nid = link.id
    return str(t.get("id") or nid), str(t.get("name") or name)


def _peer_node(state: AppState, t: dict, data: Optional[dict]) -> Node:
    """A cluster target as a node, `data` its /api/cluster/local answer (None: none now).
    One that is known by its address only (never answered) has no id ("")."""
    from .cluster import peer_caps

    nid, name = _met(state, t)
    if data is not None:
        nid, name = str(data.get("id") or nid), str(data.get("name") or name)
    addr = _cluster.peer_addr(t["ip"], t["port"])
    if nid and not _NODE.fullmatch(nid):
        nid = re.sub(r"[^A-Za-z0-9_.-]", "", nid)[:64]
    if data is not None:
        nid = nid or addr
        if not t.get("id"):
            _cluster._remember(_MET.setdefault(state, {}), _cluster._target_key(t),
                               (nid, name), 512)
    url = ""
    with contextlib.suppress(ValueError):
        url = _cluster.peer_url(t["scheme"], t["ip"], t["port"])
    node = Node(id=nid, name=(name or addr)[:64], kind="peer", addr=addr, url=url, target=t,
                version=str((data or {}).get("version") or "")[:40])
    if data is None:
        node.status = "unreachable"
        node.detail = _("it does not answer the cluster's request")
    elif HISTORY_CAP not in peer_caps(data):
        node.status, node.detail = "old", old_text(node.name)
    return node


def _remote_node(fn: Any, seen: dict[str, Any]) -> Node:
    from ...updates.fleet import addr_of

    info = seen.get("info") or {}
    node = Node(id="fleet:" + fn.id, name=fn.name, kind="remote", addr=addr_of(fn.url),
                url=fn.url, version=str(info.get("version") or ""), fleet=fn)
    token = seen.get("token") or {}
    if seen.get("status") != "ok":
        node.status = "unreachable" if seen.get("status") == "unreachable" else "error"
        node.detail = str(seen.get("detail") or seen.get("status") or "")
    elif FEATURE not in (info.get("features") or []):
        node.status, node.detail = "old", old_text(node.name)
    elif not token.get("history"):
        # (only a token with the scope History: read reads it: not one without scopes, of
        # 3.5 or pasted, whatever its role)
        node.status = "forbidden"
        node.detail = _("this node's token for {0} can't read its traffic history: give it "
                        "the scope History: read there (Settings -> REST API token -> "
                        "Scopes...) or re-enrol the node").format(fn.name)
    return node


def who_admin(who: H.Who) -> bool:
    """May `who` see the other nodes' inventory (addresses, versions, errors), as the Fleet
    updates page shows it: an admin's session or an admin's token without scopes."""
    return who.rank >= ROLE_RANK["admin"] and not who.scope and not who.scopes


async def find_node(state: AppState, who: H.Who, node_id: str) -> Optional[Node]:
    """The node `node_id` (as all_nodes names it), None when there is none or `who` may
    not read it. Asks only what it must: a remote node's look, the addresses that cluster
    node is known at (the others only when none of them is it now: one of a node that is
    off would be waited for)."""
    if node_id in ("self", "local") or node_id == state.config.instance_id:
        return _self_node(state)
    if not _NODE.fullmatch(node_id or "") or who_anonymous(who):
        return None
    if node_id.startswith("fleet:"):
        fn = state.config.fleet.get(node_id[len("fleet:"):])
        return _remote_node(fn, await state.fleet.look(fn, fresh=False)) if fn else None
    if not state.config.cluster.active:
        return None
    targets = state.cluster.all_targets()
    known = [t for t in targets if _met(state, t)[0] == node_id]
    silent: Optional[Node] = None
    for some in (known, [t for t in targets if t not in known]):
        payloads = await asyncio.gather(*[state.cluster.fetch_peer(t) for t in some])
        for t, data in zip(some, payloads, strict=True):
            node = _peer_node(state, t, data)
            if node.id == node_id:
                if node.status != "unreachable":
                    return node
                silent = silent or node
        if silent is not None:   # (it is down)
            return silent
    return None


def who_anonymous(who: H.Who) -> bool:
    """An open-access visitor (no login): this node's history only."""
    return not who.rest and who.label == "(no login)"


# ---------------------------------------------------------------------------- local calls
class SearchBusy(Exception):
    """No place for a session search now (routes/history.py Work: the caller's or
    everybody's reads)."""


def sub_request(request: Request, key: str, query: str) -> Request:
    """`request` as one of routes/history.py's calls of the line `key` with `query`."""
    scope = dict(request.scope)
    scope["query_string"] = query.encode("latin-1", "replace")
    scope["path_params"] = {"key": key}
    return Request(scope, request.receive)


async def local_call(state: AppState, request: Request, who: H.Who, op: str, key: str,
                     query: str) -> Response:
    """One of routes/history.py's reading calls on this node, as `who`."""
    calls = H.calls_of(state)   # (the threads, limits and running pages of this node's
    if op == "search":          # history, shared with its own REST API and web UI)
        try:
            return JSONResponse(await local_search(state, query, request, who))
        except SearchBusy:
            return H._busy()
    if op == "lines":
        return JSONResponse({"lines": await overview_lines(state)})
    method = {"line": calls.line, "sessions": calls.sessions, "events": calls.events,
              "export": calls.export, "verify": calls.verify}[op]
    return await method(sub_request(request, key, query), who)


def last_archive(state: AppState, key: str) -> Optional[float]:
    """When the line's history last went to an archive destination (epoch seconds), None
    when it never did or there are none: the archive destinations' (#197)
    `state.archive.last_upload(key)`."""
    fn = getattr(getattr(state, "archive", None), "last_upload", None)
    if not callable(fn):
        return None
    try:
        value = fn(key)
    except Exception:   # (an overview shows a blank then)
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        else None


async def overview_lines(state: AppState) -> list[dict[str, Any]]:
    """This node's lines as the overview shows them: routes/history.py's line_view and the
    last archive upload ("archived", epoch seconds or None)."""
    out = []
    for item in await state.history.lines():
        view = H.line_view(item, state)
        view["archived"] = last_archive(state, item["key"])
        out.append(view)
    return out


# ---------------------------------------------------------------------------- the search
def search_query(query: str) -> dict[str, Any]:
    """The filters of a session search (user, address, kind, from, to, line, limit).
    Raises ValueError."""
    q = dict(urllib.parse.parse_qsl(query or "", keep_blank_values=True))
    raw_limit = (q.get("limit") or "").strip()
    try:
        limit = int(raw_limit) if raw_limit else SEARCH_DEFAULT
    except ValueError:
        raise ValueError(f"limit is a whole number, not {raw_limit!r}") from None
    if not 1 <= limit <= SEARCH_MAX:
        raise ValueError(f"limit is from 1 to {SEARCH_MAX}")
    line = (q.get("line") or "").strip()
    if line and history_key_kind(line) is None:
        raise ValueError("line is m-<mapping id> or c-<CAN bus id>")
    return {"user": (q.get("user") or "").strip()[:128].casefold(),
            "address": (q.get("address") or "").strip()[:128].casefold(),
            "kind": (q.get("kind") or "").strip()[:32].casefold(),
            "from": hx.parse_time(q.get("from")), "to": hx.parse_time(q.get("to")),
            "line": line, "limit": limit}


def _matches(s: dict[str, Any], f: dict[str, Any]) -> bool:
    opened, closed = s.get("opened"), s.get("closed")
    if f["to"] is not None and opened is not None and opened > f["to"]:
        return False
    if f["from"] is not None and closed is not None and closed < f["from"]:
        return False
    if f["kind"] and str(s.get("kind") or "").casefold() != f["kind"]:
        return False
    if f["user"] and f["user"] not in str(s.get("user") or "").casefold():
        return False
    return not (f["address"] and f["address"] not in str(s.get("peer") or "").casefold())


_SESSION_FIELDS = ("sid", "kind", "user", "peer", "role", "tls_subject", "opened", "closed",
                   "open", "reason", "bytes_in", "bytes_out", "frames_in", "frames_out")


def _newest_first(state: AppState, key: str) -> Iterator[dict[str, Any]]:
    """A line's sessions, newest first, each read when it is asked for: a line whose clients
    connect again and again has hundreds of thousands. Raises OSError, ValueError."""
    reader = state.history.reader(key)
    infos = reader.segments()
    for sid in reader._sids(infos, None):
        tick()   # (the CPU budget: history/budget.py)
        s = reader.session(sid, infos)
        if s is not None:
            yield s


def _session_row(s: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """A session as a search answers it, `item` its line (HistoryManager.lines())."""
    row = {k: s.get(k) for k in _SESSION_FIELDS if k in s}
    row.update(key=item["key"], label=item.get("label") or item["key"],
               line_kind=item.get("kind"), deleted=bool(item.get("deleted")))
    opened, closed = s.get("opened"), s.get("closed")
    row["duration_s"] = (round((closed - opened) / 1e9, 3)
                         if opened is not None and closed is not None else None)
    return row


def _search_lines(state: AppState, items: list[dict[str, Any]], f: dict[str, Any],
                  cancel: threading.Event) -> dict[str, Any]:
    """local_search's reading (blocking: in a worker thread). It holds one session at a time
    and the `limit` newest matches, and ends after SEARCH_BUDGET_S or when `cancel` is set,
    looked at for each session. The lines take turns (SEARCH_TURN_S, each its first one
    within the budget), so one with very many sessions does not hide the others."""
    deadline = time.monotonic() + SEARCH_BUDGET_S
    newest: list[tuple[int, int, int, dict[str, Any]]] = []   # (a heap: the oldest first)
    matched = 0

    def read(item: dict[str, Any], sessions: Iterator[dict[str, Any]], until: float) -> bool:
        """A turn of a line; is there more of it to read?"""
        nonlocal matched
        for s in sessions:
            if _matches(s, f):
                matched += 1
                when = (s.get("opened") or 0, s.get("sid") or 0)
                if len(newest) < f["limit"]:
                    heapq.heappush(newest, (*when, matched, _session_row(s, item)))
                elif when > newest[0][:2]:
                    heapq.heapreplace(newest, (*when, matched, _session_row(s, item)))
                # (older than all that is shown: the line's next one may still be newer, where
                # the clock was set back, or when this one opened is not known)
            if cancel.is_set() or time.monotonic() >= until:
                return True
        return False

    waiting = collections.deque(i for i in items if not f["line"] or i["key"] == f["line"])
    lines, complete = len(waiting), True
    begun: dict[str, Iterator[dict[str, Any]]] = {}
    while waiting:
        now = time.monotonic()
        if cancel.is_set() or now >= deadline:   # (a budget of 0: nothing is read)
            complete = False
            break
        item = waiting.popleft()
        turn = SEARCH_TURN_S
        try:
            if item["key"] not in begun:
                turn = min(turn, (deadline - now) / (lines - len(begun)))
                begun[item["key"]] = _newest_first(state, item["key"])
            if read(item, begun[item["key"]], min(now + turn, deadline)):
                waiting.append(item)
        except (OSError, ValueError):   # (a line that can't be read is left out)
            continue
    return {"sessions": [row for *_when, row in sorted(newest, reverse=True)],
            "truncated": matched > f["limit"] or not complete, "complete": complete}


async def local_search(state: AppState, query: str, request: Optional[Request] = None,
                       who: Optional[H.Who] = None) -> dict[str, Any]:
    """The sessions of this node's lines that match (search_query; metadata only), newest
    first: {"sessions": [{key, label, line_kind, deleted, the session's fields,
    duration_s}], "truncated": more matched than the limit, or not every line was read,
    "complete": every line was read}. It reads for at most SEARCH_BUDGET_S
    (_search_lines), in the history's read threads and with a
    read's place of the caller (routes/history.py Work, acting(): another node's users each
    their own, a few per token), and a caller has one at a time (a newer one ends the one
    before, as its events pages, and so has a place). Raises ValueError, SearchBusy."""
    f = search_query(query)
    work = H.calls_of(state).work
    place = H.acting(request, who) if request is not None and who is not None \
        else H.Place("")
    what = ("session-search", place.user)
    cancel = work.begin(what)
    try:
        if not await work.enter("read", *place):
            raise SearchBusy()
        try:
            items = await state.history.lines()
            cpu = H.cpu_kind("read", request, who) if request is not None and who is not None \
                else "search"
            return await work.run("read", _search_lines, state, items, f, cancel, cpu=cpu,
                                  cancel=cancel)
        finally:
            work.leave("read", *place)
    finally:
        work.end(what, cancel)
        cancel.set()   # (one still read when the call ends early stops)


# ---------------------------------------------------------------------------- remote calls
def _strip(event: dict[str, Any]) -> dict[str, Any]:
    """An event without the traffic: what a viewer's own events have (an allow list, so a
    field added later is not shown to viewers by mistake)."""
    return {k: v for k, v in event.items() if k in EVENT_KEYS_NO_CONTENT}


def strip_content(op: str, body: Any, who: H.Who) -> Any:
    """An answer of another node as `who` may see it here: a viewer's has no content."""
    if who.content or not isinstance(body, dict):
        return body
    if op == "events" and isinstance(body.get("events"), list):
        body = dict(body, events=[_strip(e) if isinstance(e, dict) else e
                                  for e in body["events"]], content=False)
    elif op == "line":
        body = dict(body, content=False)
    return body


def content_refused(op: str, query: str, who: H.Who) -> bool:
    """Would the call show `who` the traffic itself, which their role here does not let
    them see (a search in it, a download that holds it)?"""
    if who.content:
        return False
    q = dict(urllib.parse.parse_qsl(query or "", keep_blank_values=True))
    # (any text is one, as routes/history.py filters_of takes it there: also a blank)
    searching = any(q.get(k) for k in ("q", "qhex", "can_id"))
    if op == "events":
        return searching
    if op == "export":
        info = hx.FORMATS.get(q.get("format") or "text")
        return searching or info is None or info.content
    return False


def _remote_path(op: str, key: str, query: str) -> str:
    q = f"?{query}" if query else ""
    if op == "lines":
        return "/api/v1/history/overview?nodes=local"
    if op == "search":
        return "/api/v1/history/search?" + (f"{query}&" if query else "") + "nodes=local"
    if op == "line":
        return f"/api/v1/history/{key}{q}"
    return f"/api/v1/history/{key}/{op}{q}"


def _peer_fields(op: str, key: str, query: str, who: H.Who) -> list[tuple[str, str]]:
    scope = "history-read" if "history-read" in who.scopes or who.scope == "history-read" \
        else ""
    return [("op", op), ("key", key), ("query", query), (ROLE_FIELD, who.role),
            (SCOPE_FIELD, scope), (LANG_FIELD, i18n.DEFAULT if who.rest else i18n.current())]


class PeersBusy(Exception):
    """No place for a request to a cluster node came free (_peer_place)."""


@contextlib.asynccontextmanager
async def _peer_place(state: AppState, who: H.Who, node: Node, op: str,
                      cancel: Optional[threading.Event] = None) -> AsyncIterator[None]:
    """A place among the requests to cluster nodes for their history while one runs (each
    holds a thread of the few all peer requests share: routes/history.py PEER_READS), at
    most USER_READS for a caller; raises PeersBusy when none came free in time, or once
    `cancel` is set. What does not share a caller's places with their reads of a line:
      * the calls asked of every node at once (the overview's, a search's) have half of all
        the places, for everybody's together, and wait longer for them, so a search over
        many nodes neither fails for it nor keeps the others from reading;
      * the tab's header, a download's opening, a chain check (half of the places, all of
        them together: an older node holds one until the check is done)."""
    work = H.calls_of(state).work
    user, group = f"{who.user}|{op}", ""
    if op in ("lines", "search"):
        user, group = f"{user}|{node.id}", "every node"
    elif op == "verify":
        group = "verify"
    elif op in ("sessions", "events"):
        user = who.user
    end = time.monotonic() + (H.SLOT_WAIT_S if op in ("line", "sessions", "events", "head")
                              else TURN_WAIT_S)
    while not await work.enter("peer", user, group, wait_s=min(0.5, H.SLOT_WAIT_S)):
        if time.monotonic() >= end or (cancel is not None and cancel.is_set()):
            raise PeersBusy()
    try:
        yield
    finally:
        work.leave("peer", user, group)


async def _ask_peer(state: AppState, node: Node, who: H.Who, op: str,
                    fields: list[tuple[str, str]]) -> tuple[int, Any]:
    """A signed request to a cluster node for its history: (status, its JSON answer)."""
    work = H.calls_of(state).work
    # (a user's newer search ends the older one on each node: one still waiting for its
    # place here is not sent any more, or it would end the newer one there)
    what = ("search-of-node", who.user, node.id)
    cancel = work.begin(what) if op == "search" else threading.Event()
    try:
        async with _peer_place(state, who, node, op, cancel):
            if cancel.is_set():
                raise PeersBusy()
            data = await state.cluster.post_peer(node.target or {}, PEER_PATH, fields,
                                                 timeout=PEER_TIMEOUT_S, actor=actor_of(who),
                                                 signed=True)
    except PeersBusy:
        if cancel.is_set():
            return 200, {"sessions": [], "truncated": True, "complete": False}
        return 429, H.busy_body()
    finally:
        work.end(what, cancel)
    if not isinstance(data, dict) or not isinstance(data.get("status"), int):
        return 502, _unsigned(node)
    return data["status"], data.get("body")


def _unsigned(node: Node) -> dict[str, str]:
    return {"error": "unreachable",
            "detail": _("{0} did not answer (signed) for its history").format(node.name)}


def _encoded(body: dict[str, Any]) -> bytes:
    """JSONResponse's bytes of a page of events, made event by event (in a worker thread:
    the other threads run in between)."""
    def text(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return ("{" + ",".join(
        f"{text(str(k))}:" + ("[" + ",".join(text(x) for x in v) + "]" if isinstance(v, list)
                              else text(v)) for k, v in body.items()) + "}").encode("utf-8")


def _answer(status: int, body: Any) -> JSONResponse:
    """Another node's JSON answer (a 429 with this node's Retry-After: its own is not in
    what a cluster node sends)."""
    return JSONResponse(body, status_code=status,
                        headers=H.RETRY_AFTER if status == 429 else None)


def actor_of(who: H.Who) -> str:
    """The acting user sent to a cluster node (its audit log names them as this node's)."""
    return who.label or who.user or "?"


def acting_header(state: AppState, who: H.Who) -> dict[str, str]:
    """X-Ser2net-Acting-User for a remote node: "<this node>/<user>", percent-encoded (an
    HTTP header is Latin-1; user names need not be) - that node's audit log names them as
    this node's claim (it acts with the token alone)."""
    raw = plain_text(f"{node_label(state.config.admin_ui)}/{actor_of(who)}", H.ACTING_MAX)
    encoded = urllib.parse.quote(raw, safe=" /:()@._-")
    if len(encoded) > ACTING_ENCODED_MAX:   # (long names in 3-byte characters: cut, whole %XX)
        encoded = re.sub(r"%[0-9A-Fa-f]?$", "", encoded[:ACTING_ENCODED_MAX])
    return {H.ACTING_HEADER: encoded}


async def node_json(state: AppState, node: Node, who: H.Who, op: str, key: str,
                    query: str) -> tuple[int, Any]:
    """A reading call (not a download) on another node: (status, its JSON answer as `who`
    may see it here: no traffic for a viewer, no details of the node's errors for one who
    is not an admin - plain_error)."""
    status, body = await _node_json(state, node, who, op, key, query)
    return status, plain_error(node, who, status, strip_content(op, body, who))


async def _node_json(state: AppState, node: Node, who: H.Who, op: str, key: str,
                     query: str) -> tuple[int, Any]:
    # (the texts in the caller's language: a page's call is translated, the REST API's
    # English; a node's own detail is as it came)
    if node.status == "old":
        return 501, {"error": "old_node", "detail": _old_said(node.name)}
    if node.status == "forbidden":
        return 403, {"error": "forbidden", "detail": node.detail}
    if node.status != "ok":
        return 502, {"error": "unreachable", "detail": node.detail or _("it does not answer")}
    if node.kind == "peer" and node.target is not None:
        return await _ask_peer(state, node, who, op, _peer_fields(op, key, query, who))
    from ...updates.fleetnet import NodeError

    try:
        r = await state.fleet.get(node.fleet, _remote_path(op, key, query),
                                  limit=REMOTE_REPLY_MAX, headers=acting_header(state, who))
    except NodeError as e:
        if e.code == "too-large":   # (as a cluster node's answer that is too large)
            return 413, {"error": "too_large",
                         "detail": _("{0}: ask for fewer records (limit)").format(e)}
        return 502, {"error": "unreachable", "detail": str(e)}
    status, body = r.status, r.data
    if status == 403:
        body = {"error": "forbidden", "detail": _("its token may not read this there")
                + (f": {body.get('detail')}" if isinstance(body, dict) and
                   body.get("detail") else "")}
    if op == "lines" and status == 200 and isinstance(body, dict):
        nodes = body.get("nodes") or []
        body = {"lines": (nodes[0].get("lines") or []) if nodes and isinstance(
            nodes[0], dict) else []}
    if op == "search" and status == 200 and isinstance(body, dict):
        return _remote_search(node, body)
    return status, body


def _remote_search(node: Node, body: dict[str, Any]) -> tuple[int, Any]:
    """A remote node's answer to its own search (nodes=local): whether it ran there, and
    read every line, is in its node's entry - one that did not run (busy there, or failed)
    is no answer of 0 sessions."""
    nodes = body.get("nodes")
    entry = nodes[0] if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict) \
        else None
    if entry is None:
        return 502, {"error": "unreachable", "detail": _(
            "{0}'s answer is not a session search").format(node.name)}
    there = entry.get("status")
    if there == "busy":
        return 429, {"error": "busy", "detail": str(entry.get("detail") or "")
                     or _("too many at a time there: try again in a moment")}
    if there != "ok":
        return 502, {"error": "unreachable", "detail": str(entry.get("detail") or "")
                     or _("its search did not run ({0})").format(str(there)[:40])}
    return 200, dict(body, complete=entry.get("complete") is not False)


def plain_error(node: Node, who: H.Who, status: int, body: Any) -> Any:
    """Another node's error answer as `who` may see it: an admin as it is; anybody else
    without the node's details (certificates, connection errors, redirects, what its token
    may do there - the inventory the Fleet updates page keeps for admins), with a plain
    text for its kind. A validation answer (400), "not found" (404) and a check that takes
    longer than this node waits (_too_long) stay: they are about the request."""
    if who_admin(who) or status < 400 or status in (400, 404) or not isinstance(body, dict):
        return body
    error, name = str(body.get("error") or "failed"), node.called(False)
    if error == "timeout":
        return body
    text = {"old_node": _old_said(name),
            "forbidden": (_("this node's token for {0} can't read it there").format(name)
                          if node.kind == "remote" else
                          _("{0} does not allow it").format(name)),
            "too_large": _("the answer is too large: ask for fewer records (limit)"),
            "busy": _("too many at a time: try again in a moment"),
            "unavailable": _("a package this download needs is missing on {0}").format(name),
            "insufficient_storage": _("there is no room on the data disk of {0} for this "
                                      "download now").format(name),
            "unreachable": _("{0} does not answer").format(name)}.get(
                error) or _("{0} could not do it").format(name)
    return {"error": error, "detail": text}


# downloads (and chain checks) of other nodes running through each app: RELAY_MAX at most,
# RELAY_PER_CALLER of them for one caller (counted under _RELAY_LOCK: a download is given back
# from the event loop or from Starlette's threads); each read on a thread of its own (_Reader)
_RELAYING: "weakref.WeakKeyDictionary[Any, dict[str, int]]" = weakref.WeakKeyDictionary()
_RELAY_LOCK = threading.Lock()


def relays(state: AppState) -> dict[str, int]:
    """The downloads relayed now: caller -> how many ("" -> all of them)."""
    with _RELAY_LOCK:
        return dict(_RELAYING.get(state) or {})


class _Slot:
    """A relayed download's place (RELAY_MAX, RELAY_PER_CALLER), taken at once when a
    download is admitted - before anything is awaited - and given back once (release()):
    when the download ends, fails, or never starts."""

    def __init__(self, state: AppState, caller: str) -> None:   # (under _RELAY_LOCK)
        self.state, self.caller, self.held = state, caller, True
        counts = _RELAYING.setdefault(state, {})
        counts[""] = counts.get("", 0) + 1
        counts[caller] = counts.get(caller, 0) + 1

    def release(self) -> None:
        with _RELAY_LOCK:
            if not self.held:
                return
            self.held = False
            counts = _RELAYING.get(self.state) or {}
            for k in ("", self.caller):
                counts[k] = counts.get(k, 1) - 1
                if counts[k] <= 0:
                    counts.pop(k, None)


def _admit(state: AppState, who: H.Who) -> Optional[_Slot]:
    """A place for one more relayed download of `who` (None: RELAY_MAX downloads run, or
    RELAY_PER_CALLER of `who`'s) - checked and taken in one step, before anything is
    awaited."""
    caller = who.user or who.label or "?"
    with _RELAY_LOCK:
        counts = _RELAYING.get(state) or {}
        if counts.get("", 0) >= RELAY_MAX or counts.get(caller, 0) >= RELAY_PER_CALLER:
            return None
        return _Slot(state, caller)


def _relays_busy() -> JSONResponse:
    return _answer(429, {"error": "busy", "detail": _(
        "{0} downloads of other nodes run through this node already, or {1} of yours: try "
        "again in a moment").format(RELAY_MAX, RELAY_PER_CALLER)})


class _Reader:
    """The thread a relayed download is read on: one of its own for the download's whole
    life (its head, every frame, its close). A read that a close from another thread broke
    can leave an error behind in its thread's TLS state that fails that thread's next read
    of another connection; a thread of its own is never handed another download. end()
    wakes the read under way at once and closes the stream on this thread after it, so
    the event loop never waits for a read."""

    def __init__(self) -> None:
        self.pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="history-relay")
        self.stream: Any = None   # (what end() closes: set as soon as there is one)
        self._lock = threading.Lock()
        self._ended = False

    async def run(self, fn: Callable[..., Any], *args: Any) -> Any:
        try:
            return await asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)
        except RuntimeError:   # (ended meanwhile: no more reads)
            raise OSError("the download was ended") from None

    def end(self) -> None:
        """Ends the download's stream, once, from any thread."""
        with self._lock:
            if self._ended:
                return
            self._ended = True
        stream = self.stream
        if stream is not None:
            wake = getattr(stream, "wake", None)
            if callable(wake):
                with contextlib.suppress(Exception):
                    wake()
            self.pool.submit(_close_quietly, stream)
        self.pool.shutdown(wait=False)


def _close_quietly(stream: Any) -> None:
    with contextlib.suppress(Exception):
        stream.close()


async def node_export(state: AppState, node: Node, who: H.Who, key: str,
                      query: str) -> Response:
    """A download of another node's line, passed on as it comes."""
    if node.status != "ok":
        status, body = await node_json(state, node, who, "export", key, query)
        return _answer(status, body)
    slot = _admit(state, who)
    if slot is None:
        return _relays_busy()
    reader = _Reader()

    def done() -> None:   # (also when the download never started: the client went away)
        slot.release()
        reader.end()
    try:
        opened = await _open_answer(state, node, who, "export", key, query, reader)
    except BaseException:
        done()
        raise
    if isinstance(opened, Response):   # (refused there, or no answer: not a download)
        done()
        return opened
    read, media, disposition = opened
    name = _filename(disposition) or hx.filename(key, "text", None, None, False)
    state.audit(who.ip, ("api_" if who.rest else "") + "history_export",
                f"{node.name}: {key} {_shown(query)}", user=who.label)
    return _Passed(_relay(state, node, reader, read, done), done, media_type=_media(media),
                   headers={"Content-Disposition": H._disposition(name),
                            "X-Content-Type-Options": "nosniff"})


class _Passed(StreamingResponse):
    """A download passed on as it comes - another node's through this one (node_export),
    or this node's framed for another node (_framed_response) - metered as routes/history.py's
    own downloads are (a client that takes less than SLOW_RATE for SLOW_WINDOW_S is broken
    off, so it never holds a place there and here for long), with `on_end` run once however
    it ends: done, failed, the client gone (GuardMiddleware's until_gone cancels the
    handling then), even before its first piece."""

    def __init__(self, content: Any, on_end: Callable[[], None], **kw: Any) -> None:
        self._on_end: Optional[Callable[[], None]] = on_end
        super().__init__(content, **kw)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        meter = H._Meter()

        async def metered(message: Any) -> None:
            if message.get("type") == "http.response.body" and message.get("body"):
                await meter.send(send, message)
            else:
                await send(message)
        try:
            await super().__call__(scope, receive, metered)
        finally:
            on_end, self._on_end = self._on_end, None
            if on_end is not None:
                on_end()


async def node_head(state: AppState, node: Node, who: H.Who, key: str,
                    query: str) -> Response:
    """A HEAD of a download of another node's line: a HEAD there (its headers: nothing
    made, and not audited, here or there - as a HEAD of this node's own download), after a
    look whether its GET would find a place here."""
    if node.status != "ok":
        status, body = await node_json(state, node, who, "export", key, query)
        return _answer(status, body)
    slot = _admit(state, who)
    if slot is None:
        return _relays_busy()
    slot.release()
    if node.kind == "peer" and node.target is not None:
        status, body = await _ask_peer(state, node, who, "head", [
            *_peer_fields("export", key, query, who), (METHOD_FIELD, "HEAD")])
        head = body if status == 200 and isinstance(body, dict) else {}
        media = str(head.get("media_type") or "")
        disposition = str(head.get("disposition") or "")
    else:
        from ...updates.fleetnet import NodeError

        try:
            r = await state.fleet.head(node.fleet, f"/api/v1/history/nodes/self/{key}/export"
                                       + (f"?{query}" if query else ""),
                                       headers=acting_header(state, who))
        except NodeError as e:
            return JSONResponse(plain_error(node, who, 502, {"error": "unreachable",
                                                             "detail": str(e)}),
                                status_code=502)
        status, body = r.status, None
        media = r.headers.get("content-type") or ""
        disposition = r.headers.get("content-disposition") or ""
        if status != 200:   # (a HEAD's answer has no body: its status says what it was)
            body = {"error": {403: "forbidden", 404: "not_found", 413: "too_large",
                              429: "busy", 501: "unavailable",
                              507: "insufficient_storage"}.get(status, "failed"),
                    "detail": _("its token may not read this there") if status == 403
                    else f"HTTP {status}"}
    if status != 200:
        if status not in _PASSED_ON:
            status = 502
        if not isinstance(body, dict):
            body = {"error": "failed", "detail": f"HTTP {status}"}
        return _answer(status, plain_error(node, who, status, body))
    name = _filename(disposition) or hx.filename(key, "text", None, None, False)
    return H._head_answer(_media(media), {"Content-Disposition": H._disposition(name),
                                          "X-Content-Type-Options": "nosniff"})


async def node_verify(state: AppState, node: Node, who: H.Who, key: str,
                      query: str) -> Response:
    """The check of another node's line. It reads the whole line, minutes for one of several
    GB, so its answer comes as a download does: framed, with keep-alives while the node is at
    it, read on a thread of its own in one of the relayed downloads' places. A node that
    does not know this (a release before it) answers in one piece once the check is done:
    one that takes longer than this node waits for that is said so (_too_long)."""
    if node.status != "ok":
        status, body = await node_json(state, node, who, "verify", key, query)
        return _answer(status, body)
    slot = _admit(state, who)
    if slot is None:
        return H._busy()
    reader, asked = _Reader(), time.monotonic()
    try:
        opened = await _open_answer(state, node, who, "verify", key, query, reader)
        if isinstance(opened, Response):   # (refused there, no answer, an older node's whole)
            return (_too_long(node, who, time.monotonic() - asked) or opened) \
                if opened.status_code == 502 else opened
        parts: list[bytes] = []
        while (piece := await reader.run(opened[0])) is not None:
            parts.append(piece)
            if sum(map(len, parts)) > VERIFY_REPLY_MAX:
                raise OSError("the answer is too large")
        status, body = 200, json.loads(b"".join(parts))
        if isinstance(reader.stream, _cluster.PeerStream):   # (_answer_later's envelope)
            status, body = int(body["status"]), body["body"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        status, body = 502, {"error": "failed", "detail": str(e)}
    finally:
        slot.release()
        reader.end()
    return _answer(status, plain_error(node, who, status, body))


def _too_long(node: Node, who: H.Who, waited: float) -> Optional[Response]:
    """What a chain check is answered with when the node gave no answer in all the time this
    node waits for one (None: it failed sooner, the node does not answer): the node goes on
    with it, and keeps what it finds for the line's header."""
    from ...updates import fleetnet

    limit = _cluster.STREAM_READ_S if node.kind == "peer" else fleetnet.TIMEOUT_S
    if waited < limit - 0.5:
        return None
    return _answer(502, {"error": "timeout", "detail": _(
        "{0} did not answer in time: the check of a large line takes longer than this node "
        "waits for it. It goes on there, and the line’s hash chain shows its result once it "
        "is done").format(node.called(who_admin(who)))})


async def _open_answer(state: AppState, node: Node, who: H.Who, op: str, key: str,
                       query: str, reader: _Reader) -> Any:
    """The other node's answer to an "export" or a "verify", opened: (read, media type,
    Content-Disposition), its stream given to `reader` (which reads and closes it) as soon
    as there is one; or the Response to answer instead (refused there, no answer; a check's
    whole answer from a cluster node that does not stream it)."""
    if node.kind == "peer" and node.target is not None:
        fields = _peer_fields(op, key, query, who)
        if op == "verify":
            fields.append((STREAM_FIELD, "1"))
        try:
            async with _peer_place(state, who, node, op):
                status, data, stream = await state.cluster.open_stream(
                    node.target, PEER_PATH, fields, actor=actor_of(who))
        except PeersBusy:
            return H._busy()
        if stream is None:
            if not isinstance(data, dict) or not isinstance(data.get("status"), int):
                return _answer(502, plain_error(node, who, 502, _unsigned(node)))
            return _answer(data["status"], plain_error(node, who, data["status"],
                                                       data.get("body")))
        reader.stream = stream
        head = stream.head
        return (stream.read, str(head.get("media_type") or "application/octet-stream"),
                str(head.get("disposition") or ""))
    from ...updates.fleetnet import NodeError

    # (its own node path, self, frames the answer with keep-alives - FRAMED_HEADER -, so a
    # long quiet stretch of a filtered download, or a check, does not end it)
    nonce = secrets.token_hex(16)
    try:
        remote = await state.fleet.stream(
            node.fleet, f"/api/v1/history/nodes/self/{key}/{op}" + (
                f"?{query}" if query else ""),
            headers={**acting_header(state, who), FRAMED_HEADER: nonce})
    except NodeError as e:
        return JSONResponse(plain_error(node, who, 502, {"error": "unreachable",
                                                         "detail": str(e)}), status_code=502)
    reader.stream = remote
    if remote.status != 200:
        status = remote.status if remote.status in _PASSED_ON else 502
        body = remote.data if isinstance(remote.data, dict) else {
            "error": "failed", "detail": f"HTTP {remote.status}"}
        if status == 403:
            body = {"error": "forbidden", "detail": _("its token may not read this there")}
        return _answer(status, plain_error(node, who, status, body))
    ctype = (remote.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype == _cluster.STREAM_TYPE:   # (framed: signed with its token, keep-alives)
        framed = _cluster.PeerStream(remote, node.fleet.token, nonce, "fleet")
        reader.stream = framed
        try:
            await reader.run(framed.read_head)
        except OSError as e:
            return JSONResponse(plain_error(node, who, 502, {
                "error": "unreachable",
                "detail": _("its answer is not a download: {0}").format(e)}), status_code=502)
        head = framed.head
        return (framed.read, str(head.get("media_type") or "application/octet-stream"),
                str(head.get("disposition") or ""))

    def read() -> Optional[bytes]:
        return remote.read() or None   # (b"": its end - one cut off raises OSError)
    return (read, remote.headers.get("content-type") or "application/octet-stream",
            remote.headers.get("content-disposition") or "")


async def _relay(state: AppState, node: Node, reader: _Reader,
                 read: Callable[[], Optional[bytes]],
                 done: Callable[[], None]) -> AsyncIterator[bytes]:
    """The pieces of another node's download as they come, each read on the download's
    own thread (b"": nothing yet - a keep-alive -, None: the whole answer came). One that
    breaks - a frame not signed for the request (altered), the answer cut off before its
    end, the connection broken - raises here, so the response passed on is aborted and the
    client sees an incomplete download, never a complete one."""
    try:
        while True:
            piece = await reader.run(read)
            if piece is None:
                break
            if piece:
                yield piece
    except OSError as e:
        state.log(f"WARNING: history download from {node.name} broke off: {e}")
        raise
    finally:
        # (at once, also when the client went away: the read under way is woken, the
        # connection closed after it on the download's thread - which ends the download
        # on the other node)
        done()


# the media types a history download has (history/export.py FORMATS, gzip)
_MEDIA = {f.media_type.split(";")[0] for f in hx.FORMATS.values()} | {"application/gzip"}


def _media(value: str) -> str:
    """The media type of a download passed on: one a history download has, else bytes."""
    kind = value.split(";")[0].strip().lower()
    if kind not in _MEDIA:
        return "application/octet-stream"
    return f"{kind}; charset=utf-8" if kind.startswith("text/") else kind


def _filename(disposition: str) -> str:
    """The file name in a Content-Disposition, made safe (no path, no control
    characters), "" when there is none."""
    m = re.search(r"filename\*=utf-8''([^;]+)", disposition, re.I)
    name = urllib.parse.unquote(m.group(1)) if m else ""
    if not name:
        m = re.search(r'filename="([^"]*)"', disposition)
        name = m.group(1) if m else ""
    name = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", name).strip(" .")
    return name[:200]


def _shown(query: str) -> str:
    q = dict(urllib.parse.parse_qsl(query or "", keep_blank_values=True))
    fmt = q.pop("format", "text")
    span = f"{q.pop('from', '…') or '…'} .. {q.pop('to', '…') or '…'}"
    rest = ", ".join(f"{k}={v}" for k, v in sorted(q.items()) if v)[:300]
    return f"{fmt} {span}" + (f" [{rest}]" if rest else "")


# ---------------------------------------------------------------------------- the calls
def _failed_status(status: int) -> str:
    """A node's state in the overview and the search when its call answered `status`."""
    return {403: "forbidden", 429: "busy"}.get(status, "error")


class NodeCalls:
    """The calls of the module docstring (REST and web UI), for `who`."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    async def overview(self, request: Request, who: H.Who) -> Response:
        local = request.query_params.get("nodes") == "local"
        nodes = [_self_node(self.state)] if local else await all_nodes(self.state, who)
        full = who_admin(who)

        async def one(node: Node) -> dict[str, Any]:
            out = node.view(full)
            if node.kind == "self":
                out["lines"] = await overview_lines(self.state)
                return out
            status, body = await node_json(self.state, node, who, "lines", "", "")
            if status == 200 and isinstance(body, dict):
                out["lines"] = [x for x in body.get("lines") or [] if isinstance(x, dict)]
            else:
                out["lines"] = []
                if node.status == "ok":
                    out["status"] = _failed_status(status)
                    out["detail"] = (str((body or {}).get("detail") or f"HTTP {status}")
                                     if isinstance(body, dict) else f"HTTP {status}") \
                        if full else ""
            return out
        return JSONResponse({"nodes": list(await asyncio.gather(*[one(n) for n in nodes])),
                             "content": who.content})

    async def search(self, request: Request, who: H.Who) -> Response:
        query = _query(request, drop=("nodes",))
        try:
            f = search_query(query)
        except ValueError as e:
            return H._error(400, "validation", str(e))
        chosen = request.query_params.get("nodes") or "all"
        if chosen == "local":
            nodes = [_self_node(self.state)]
        else:
            nodes = await all_nodes(self.state, who)
            if chosen != "all":
                wanted = {n.strip() for n in chosen.split(",") if n.strip()}
                nodes = [n for n in nodes if n.id in wanted
                         or (n.kind == "self" and wanted & {"self", "local"})]
                # (an id no node has now - one that is off, a mistyped one: named, and the
                # search incomplete, never "0 sessions, complete")
                nodes += [Node(id=x, name=x, status="unreachable", detail=_("no such node now"),
                               kind="remote" if x.startswith("fleet:") else "peer")
                          for x in sorted(wanted - {n.id for n in nodes} - {"self", "local"})]

        full = who_admin(who)

        async def one(node: Node) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            view = node.view(full)
            if node.kind == "self":
                try:
                    body: Any = await local_search(self.state, query, request, who)
                    status = 200
                except SearchBusy:
                    body, status = {"error": "busy", "detail": _(
                        "too many at a time: try again in a moment")}, 429
            else:
                status, body = await node_json(self.state, node, who, "search", "", query)
            if status != 200 or not isinstance(body, dict):
                if view["status"] == "ok":
                    view["status"] = _failed_status(status)
                    view["detail"] = (str(body.get("detail") or f"HTTP {status}")
                                      if isinstance(body, dict) else f"HTTP {status}") \
                        if full else ""
                # (a node that did not answer - busy, failed, unreachable - leaves the
                # search incomplete; one that can't be searched, old or forbidden, is
                # listed as such)
                if view["status"] not in ("old", "forbidden"):
                    view["complete"] = False
                return view, []
            rows = [dict(r, node=node.id, node_name=view["name"], node_kind=node.kind)
                    for r in body.get("sessions") or [] if isinstance(r, dict)]
            view["count"], view["truncated"] = len(rows), bool(body.get("truncated"))
            view["complete"] = body.get("complete", True) is not False
            return view, rows
        results = await asyncio.gather(*[one(n) for n in nodes])
        rows = [r for _v, part in results for r in part]
        rows.sort(key=lambda r: (r.get("opened") or 0, r.get("sid") or 0), reverse=True)
        return JSONResponse({"sessions": rows[:f["limit"]],
                             "truncated": len(rows) > f["limit"] or any(
                                 v.get("truncated") for v, _p in results),
                             "complete": not any(v.get("complete") is False
                                                 for v, _p in results),
                             "nodes": [v for v, _p in results]})

    async def node_lines(self, request: Request, who: H.Who) -> Response:
        return await self._node(request, who, "lines")

    async def node_line(self, request: Request, who: H.Who) -> Response:
        return await self._node(request, who, "line")

    async def node_sessions(self, request: Request, who: H.Who) -> Response:
        return await self._node(request, who, "sessions")

    async def node_events(self, request: Request, who: H.Who) -> Response:
        return await self._node(request, who, "events")

    async def node_export(self, request: Request, who: H.Who) -> Response:
        return await self._node(request, who, "export")

    async def node_verify(self, request: Request, who: H.Who) -> Response:
        return await self._node(request, who, "verify")

    async def _node(self, request: Request, who: H.Who, op: str) -> Response:
        node_id = str(request.path_params.get("node", ""))
        key = str(request.path_params.get("key", ""))
        if op != "lines" and history_key_kind(key) is None:
            return H._error(404, "not_found")
        node = await find_node(self.state, who, node_id)
        if node is None:
            return H._error(404, "not_found", _("no such node (open access: this node only)")
                            if who_anonymous(who) else _("no such node"))
        query = _query(request)
        if node.kind == "self":
            signer = _remote_signer(request, who) if op in ("export", "verify") else None
            call = local_call(self.state, request, who, op, key, query)
            if op == "verify" and signer is not None:
                return _framed_response(_answer_later(call), signer)
            resp = await call
            if signer is not None and isinstance(resp, StreamingResponse):
                return _framed_response(resp, signer)
            return resp
        if content_refused(op, query, who):
            return H._forbidden_content(who)
        if op == "export":
            if request.method == "HEAD":
                return await node_head(self.state, node, who, key, query)
            return await node_export(self.state, node, who, key, query)
        if op == "verify":
            return await node_verify(self.state, node, who, key, query)
        status, body = await node_json(self.state, node, who, op, key, query)
        if op == "events" and status == 200 and isinstance(body, dict):
            # (megabytes: never encoded in one go, nor on the event loop)
            return Response(await asyncio.to_thread(_encoded, body),
                            media_type="application/json")
        return _answer(status, body)


def _remote_signer(request: Request, who: H.Who) -> Any:
    """The signer of a download, or of a chain check's answer, for another node that keeps a
    token for this one and asks for it framed (FRAMED_HEADER: its nonce): engine/cluster.py's
    frames, signed with that token (both nodes have it; TLS protects the link), with a
    keep-alive frame while there is nothing for a while - so a long quiet stretch of a
    filtered download, or a long check, does not end it there. None: the plain answer."""
    from .. import auth

    nonce = request.headers.get(FRAMED_HEADER) or ""
    token = auth.bearer_token(request)
    if not who.rest or not token or not _NONCE.fullmatch(nonce):
        return None
    return _cluster.StreamSigner(token, nonce, "fleet")


def _envelope(resp: Response) -> bytes:
    """A call's JSON answer with its status, as another node gets it: {"status", "body"},
    the body put in as it is (no decoding and encoding again)."""
    return b'{"status": %d, "body": ' % resp.status_code + bytes(resp.body or b"null") + b"}"


def _answer_later(call: Awaitable[Response]) -> StreamingResponse:
    """A call's JSON answer (_envelope) as a stream that has it once the call is done:
    framed (_framed_response), whoever asked gets keep-alives until then. The call goes on
    when they go away: what a chain check finds is kept (HistoryCalls.verify)."""
    task = asyncio.ensure_future(call)
    task.add_done_callback(lambda t: t.cancelled() or t.exception())   # (looked at, always)

    async def pieces() -> AsyncIterator[bytes]:
        yield _envelope(await asyncio.shield(task))
    return StreamingResponse(pieces(), media_type="application/json")


def _query(request: Request, drop: tuple[str, ...] = ()) -> str:
    items = [(k, v) for k, v in request.query_params.multi_items() if k not in drop]
    return urllib.parse.urlencode(items)[:QUERY_MAX]


# ---------------------------------------------------------------------------- peer-facing
async def peer_answer(state: AppState, request: Request, auth: Any, form: Any, actor: str,
                      reply: Callable[..., Response]) -> Response:
    """POST /api/cluster/history (routes/cluster.py, signed only): one of the calls above
    on this node, for a cluster node's user (`actor`: the audit log's
    "cluster-peer:NODE/USER"), with the role it says (`_actor_role`; a token's History:
    read in `_actor_scope`): this node's role rules apply to them, and what they are refused
    with is in their page's language (`_lang`; without it, and for the REST API, English).
    JSON answers go back signed as {"status", "body"} (a 403 of a call is no refusal of the
    request); a download, and a chain check's answer when `_stream` asks for it so, as a
    signed stream (engine/cluster.py STREAM_TYPE)."""
    op, key = str(form.get("op") or ""), str(form.get("key") or "")
    query = str(form.get("query") or "")[:QUERY_MAX]
    role = str(form.get(ROLE_FIELD) or "")
    if role not in ROLES or actor == "cluster-peer":   # (no user named: the least)
        role = "viewer"
    scopes = ("history-read",) if form.get(SCOPE_FIELD) == "history-read" else ()
    who = H.Who(actor, role, actor, client_ip(request), False, "", scopes)
    if op not in OPS or (op not in ("lines", "search") and history_key_kind(key) is None):
        return reply(auth, {"status": 400, "body": {"error": "invalid_request",
                                                    "detail": "op and key"}})
    head_only = op == "export" and form.get(METHOD_FIELD) == "HEAD"
    if head_only:   # (its headers: nothing made, not audited - as a HEAD here)
        request = Request(dict(request.scope, method="HEAD"), request.receive)
    signer = state.cluster.stream_signer(auth) \
        if op == "verify" and form.get(STREAM_FIELD) == "1" else None
    lang = i18n.set_language(str(form.get(LANG_FIELD) or ""))   # (none: English)
    try:
        call = local_call(state, request, who, op, key, query)
        if signer is not None:
            return _framed_response(_answer_later(call), signer,
                                    headers={_cluster.AUTH_HEADER: _cluster.AUTH_SCHEME})
        resp = await call
    except ValueError as e:
        return reply(auth, {"status": 400, "body": {"error": "validation",
                                                    "detail": str(e)}})
    finally:
        i18n.reset(lang)
    if head_only and resp.status_code == 200 and not isinstance(resp, StreamingResponse):
        return reply(auth, {"status": 200, "body": {
            "media_type": resp.headers.get("content-type", ""),
            "disposition": resp.headers.get("content-disposition", "")}})
    if isinstance(resp, StreamingResponse):
        signer = state.cluster.stream_signer(auth)
        if signer is None:
            _finish(resp)
            return reply(auth, {"status": 403, "body": {"error": "forbidden",
                                                        "detail": "signed requests only"}})
        return _framed_response(resp, signer,
                                headers={_cluster.AUTH_HEADER: _cluster.AUTH_SCHEME})
    if len(resp.body or b"") > PEER_REPLY_MAX:   # (more than the asking node takes: not built)
        return reply(auth, {"status": 413, "body": {
            "error": "too_large", "detail": f"the answer is larger than {PEER_REPLY_MAX} "
                                            "bytes: ask for fewer records (limit)"}})
    out = _envelope(resp)
    answer = Response(out, media_type="application/json")
    answer.headers[_cluster.AUTH_HEADER] = state.cluster.reply_auth(auth, 200, out)
    return answer


def _finish(resp: Response) -> None:
    """The end of a download whose pieces another response passed on (routes/history.py
    _Download.finish: its making stopped, its place given back), once."""
    finish = getattr(resp, "finish", None)
    if callable(finish):
        with contextlib.suppress(Exception):
            finish()


def _framed_response(resp: StreamingResponse, signer: Any,
                     headers: Optional[dict[str, str]] = None) -> StreamingResponse:
    """`resp`'s download as a signed stream (_framed); it ends `resp` however it ends, also
    when it never starts (the asking node went away first)."""
    return _Passed(_framed(resp, signer), lambda: _finish(resp),
                   media_type=_cluster.STREAM_TYPE, headers=headers)


async def _framed(resp: StreamingResponse, signer: Any) -> AsyncIterator[bytes]:
    """A download of this node as a signed stream for the cluster node that asked: its
    head, its pieces as they come (a keep-alive frame while there is nothing for a
    while), the end frame; every frame signed (engine/cluster.py STREAM_TYPE)."""
    head = {"media_type": resp.media_type or "application/octet-stream",
            "disposition": resp.headers.get("content-disposition", "")}
    yield signer.frame(_cluster.FRAME_HEAD, json.dumps(head).encode("utf-8"))
    it = resp.body_iterator.__aiter__()
    pending: Optional[asyncio.Future] = None
    try:
        while True:
            pending = asyncio.ensure_future(it.__anext__())
            while not (await asyncio.wait({pending}, timeout=_cluster.STREAM_KEEPALIVE_S))[0]:
                yield signer.frame(_cluster.FRAME_KEEP)
            try:
                piece = pending.result()
            except StopAsyncIteration:
                pending = None
                break
            pending = None
            data = piece.encode("utf-8") if isinstance(piece, str) else bytes(piece)
            for i in range(0, len(data), _cluster.STREAM_FRAME_MAX):
                yield signer.frame(_cluster.FRAME_DATA, data[i:i + _cluster.STREAM_FRAME_MAX])
        yield signer.end()
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(BaseException):
                await pending
        elif pending is not None and not pending.cancelled():
            pending.exception()   # (retrieved: closed at a yield after it ended)
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()
        _finish(resp)


# ---------------------------------------------------------------------------- the routes
# (method, path under the base, NodeCalls method); every call reads (a viewer may)
CALLS: tuple[tuple[str, str, str], ...] = (
    ("GET", "/overview", "overview"),
    ("GET", "/search", "search"),
    ("GET", "/nodes/{node}", "node_lines"),
    ("GET", "/nodes/{node}/{key}", "node_line"),
    ("GET", "/nodes/{node}/{key}/sessions", "node_sessions"),
    ("GET", "/nodes/{node}/{key}/events", "node_events"),
    ("GET", "/nodes/{node}/{key}/export", "node_export"),
    ("GET", "/nodes/{node}/{key}/verify", "node_verify"),
)


def api_routes(state: AppState) -> list[Route]:
    """The REST API's calls (build_api_routes takes them in, before routes/history.py's:
    its /history/{key} would take /history/overview)."""
    calls = NodeCalls(state)

    def endpoint(handler: Callable[..., Any]) -> Callable[..., Any]:
        async def run(request: Request) -> Response:
            return await handler(request, H.who_of_token(request))
        return run
    return [Route(H.API_BASE + path, endpoint(getattr(calls, name)), methods=[method])
            for method, path, name in CALLS]


def ui_routes(ctx: Ctx) -> list[BaseRoute]:
    """The web UI's calls (/api/history/...) and the pages."""
    state = ctx.state
    calls = NodeCalls(state)

    def endpoint(handler: Callable[..., Any]) -> Callable[..., Any]:
        async def run(request: Request) -> Response:
            if deny := ctx.require_role(request, "viewer"):
                return deny
            who = H.who_of_session(request)
            if who is None:
                return H._error(401, "unauthorized")
            return await handler(request, who)
        return run

    async def overview_page(request: Request) -> Response:
        """GET /history: every line of every node, and the session search."""
        if deny := ctx.require_role(request, "viewer"):
            return deny
        who = H.who_of_session(request)
        return ctx.render(request, "history_overview.html",
                          anonymous=who is None or who_anonymous(who),
                          content=bool(who and who.content))

    async def node_page(request: Request) -> Response:
        """GET /history/nodes/<node>/<key>: a line of another node, its History tab."""
        if deny := ctx.require_role(request, "viewer"):
            return deny
        who = H.who_of_session(request)
        node_id, key = str(request.path_params["node"]), str(request.path_params["key"])
        kind = history_key_kind(key)
        if who is None or kind is None:
            return HTMLResponse(_("There is no traffic history of that mapping or CAN bus."),
                                status_code=404)
        node = await find_node(state, who, node_id)
        if node is not None and node.kind == "self":
            from ..proxy import redirect
            return redirect(request, f"/history/{key}")
        if node is None:
            return HTMLResponse(_("There is no such node, or it is not one this node may "
                                  "read the history of."), status_code=404)
        line: Optional[dict[str, Any]] = None
        problem, name = "", node.called(who_admin(who))
        if node.status == "old":
            problem = _("History needs 3.6 on {0}.").format(name)
        elif node.status == "forbidden":
            problem = _("This node’s token for {0} can’t read its traffic history: give it the "
                        "scope History: read there (Settings → REST API token → Scopes…) or "
                        "re-enrol the node.").format(name)
        elif node.kind == "remote" and node.status != "ok" and node.detail and who_admin(who):
            # (why: for admins, as the Fleet updates page says it)
            problem = _("{0} does not answer: {1}").format(name, node.detail)
        elif node.status == "unreachable":
            problem = _("{0} does not answer.").format(name)
        elif node.status != "ok":
            problem = _("{0} can’t be read now.").format(name)
        else:
            status, body = await node_json(state, node, who, "line", key, "")
            if status == 200 and isinstance(body, dict):
                line = body
            elif status == 404:
                return HTMLResponse(_("There is no traffic history of that mapping or CAN "
                                      "bus."), status_code=404)
            else:
                problem = _("{0} did not answer for the history: {1}").format(
                    name, (body or {}).get("detail") if isinstance(body, dict)
                    and who_admin(who) else f"HTTP {status}")
        label = str((line or {}).get("label") or kind[1])
        content = who.content and (line or {}).get("content", True) is not False
        line_kind = "can" if key.startswith("c-") else "mapping"
        modbus = str((line or {}).get("modbus") or ("" if line_kind == "can" else "option"))
        history = {"key": key, "label": label, "kind": line_kind, "content": content,
                   "is_admin": False, "modbus": modbus if modbus in ("always", "option", "")
                   else "option", "encoding": str((line or {}).get("encoding") or "utf-8"),
                   "formats": [{"name": f.name, "title": H.format_title(f.name)}
                               for f in hx.formats_for(line_kind, content)],
                   "default_mb": state.config.history.default_mb, "max_mb": 0,
                   "page": H.EVENTS_DEFAULT, "remote": True,
                   "api": "/api/history/nodes/" + urllib.parse.quote(node.id, safe=":")
                          + "/" + key,
                   "node": node.id, "node_name": name}
        shown = {"key": key, "label": label, "kind": line_kind,
                 "deleted": bool((line or {}).get("deleted")), "id": kind[1]}
        return ctx.render(request, "history.html", line=shown, history=history,
                          remote=node.view(who_admin(who)), problem=problem,
                          status_code=200)

    return [
        *(Route(H.UI_BASE + path, endpoint(getattr(calls, name)), methods=[method])
          for method, path, name in CALLS),
        Route("/history", overview_page),
        Route("/history/nodes/{node}/{key}", node_page),
    ]


def routes(ctx: Ctx) -> list[BaseRoute]:
    return ui_routes(ctx)


# ---------------------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    node = {"type": "object", "description": "A node whose traffic history this node reads "
                                             "(API 1.10.0, feature `history-fleet`).",
            "properties": {
                "node": {"type": "string", "description": "its id: this node's and a "
                                                          "cluster node's node id, "
                                                          "fleet:<id> for a remote node of "
                                                          "Fleet updates; \"\" for a cluster "
                                                          "node added by hand that has not "
                                                          "answered yet (its id is not "
                                                          "known)"},
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["self", "peer", "remote"]},
                "addr": {"type": "string"}, "url": {"type": "string"},
                "version": {"type": "string"},
                "status": {"type": "string", "enum": ["ok", "old", "unreachable",
                                                      "forbidden", "busy", "error"],
                           "description": "old: a release before 3.6.0 (\"history needs 3.6 "
                                          "on <node>\"); forbidden: its token may not read "
                                          "the history there; busy: no place for the call "
                                          "there now (try again)"},
                "detail": {"type": "string"}}}
    line = {"allOf": [{"$ref": "#/components/schemas/HistoryLine"}, {
        "type": "object", "properties": {
            "archived": {"type": "number", "nullable": True,
                         "description": "the last upload of the line's history to an "
                                        "archive destination (epoch seconds); null: none"}}}]}
    return {
        "HistoryNode": node,
        "HistoryOverview": {"type": "object", "properties": {
            "nodes": {"type": "array", "items": {"allOf": [
                {"$ref": "#/components/schemas/HistoryNode"},
                {"type": "object", "properties": {"lines": {"type": "array",
                                                            "items": line}}}]}},
            "content": {"type": "boolean", "description": "the caller sees the traffic"}}},
        "HistorySearch": {"type": "object", "properties": {
            "sessions": {"type": "array", "items": {
                "type": "object", "additionalProperties": True,
                "description": "node, node_name, key, label, line_kind, deleted, sid, kind, "
                               "user, peer, role, tls_subject, opened / closed (ns), "
                               "duration_s, open, reason, bytes_in, bytes_out (frames_in, "
                               "frames_out for CAN)"}},
            "truncated": {"type": "boolean", "description": "more sessions matched: narrow "
                                                            "the search"},
            "complete": {"type": "boolean", "description": "false: a node did not read "
                                                           "every line, or its search did "
                                                           "not run (its status: busy, "
                                                           "error, unreachable - also an id "
                                                           "of ?nodes= that no node has "
                                                           "now)"},
            "nodes": {"type": "array", "items": {"allOf": [
                {"$ref": "#/components/schemas/HistoryNode"},
                {"type": "object", "properties": {"count": {"type": "integer"},
                                                  "truncated": {"type": "boolean"},
                                                  "complete": {"type": "boolean"}}}]}}}},
    }


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    def q(name: str, description: str, kind: str = "string") -> dict[str, Any]:
        return {"name": name, "in": "query", "required": False, "schema": {"type": kind},
                "description": description}

    node = {"name": "node", "in": "path", "required": True, "schema": {"type": "string"},
            "description": "a node id (this node's, a cluster node's) or fleet:<id> (a "
                           "remote node of Fleet updates)"}
    key = {"name": "key", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "m-<mapping id> or c-<CAN bus id>"}
    how = (" A cluster node is asked with signed cluster requests that carry the calling "
           "token's name, role and History: read scope (it applies its own rules to them); a "
           "remote node of Fleet updates with the token kept for it, which must have the "
           "scope History: read there (else 403; a token without scopes never reads it), with "
           "X-Ser2net-Acting-User naming the caller. This node applies the calling token's "
           "role too: a viewer token gets no traffic, and only an admin's token gets the other "
           "nodes' addr, url, version and detail. A node before 3.6.0: 501 old_node "
           "(\"history needs 3.6 on <node>\"); one that does not answer: 502; a cluster "
           "node's answer larger than this node takes: 413. Feature `history-fleet`.")
    same = " As the same call of this node's lines (/history/{key}/...)."

    def passed_on(o: dict[str, Any]) -> dict[str, Any]:
        """The answers a call passed on to another node adds (`how`)."""
        o["responses"].update({c: {"$ref": f"#/components/responses/{n}"} for c, n in (
            ("413", "ReplyTooLarge"), ("429", "HistoryBusy"), ("501", "Unavailable"),
            ("502", "BadGateway"))})
        return o

    return {
        "/history/overview": {"get": op(
            "Every line of every node: size, limit, coverage, chain, last archive",
            ("200", "HistoryOverview", "the nodes and their lines"),
            parameters=[q("nodes", "local: this node only")],
            description="This node, the LAN cluster's nodes and the remote nodes of Fleet "
                        "updates, each with its state; deleted lines marked." + how)},
        "/history/search": {"get": op(
            "Search the sessions of every node's lines (metadata only)",
            ("200", "HistorySearch", "the sessions, newest first"), "BadRequest",
            parameters=[q("user", "the user (or token) contains this"),
                        q("address", "the address contains this"),
                        q("kind", "the session's kind (raw, telnet, console, ...)"),
                        q("from", "open at some time from this (RFC 3339 or epoch ns)"),
                        q("to", "... up to this"),
                        q("line", "one line's key only"),
                        q("limit", f"1..{SEARCH_MAX} ({SEARCH_DEFAULT})", "integer"),
                        q("nodes", "all (default), local, or node ids, comma-separated")],
            description="Sessions only, never the traffic: for every token." + how)},
        "/history/nodes/{node}": {"get": passed_on(op(
            "A node's lines", ("200", "HistoryLines", "its lines"), "NotFound",
            parameters=[node], description=how.strip()))},
        "/history/nodes/{node}/{key}": {"get": passed_on(op(
            "A line of a node", ("200", "HistoryLine", "the line"), "NotFound",
            parameters=[node, key], description=same + how))},
        "/history/nodes/{node}/{key}/sessions": {"get": passed_on(op(
            "The sessions of a node's line", ("200", "HistorySessions", "newest first"),
            "BadRequest", "NotFound", parameters=[node, key, *H.query_parameters("sessions")],
            description=same + how))},
        "/history/nodes/{node}/{key}/events": {"get": passed_on(op(
            "The events of a node's line", ("200", "HistoryEvents", "a page"), "BadRequest",
            "NotFound", operator=True, parameters=[node, key, *H.query_parameters("events")],
            description=same + how))},
        "/history/nodes/{node}/{key}/export": {"get": {**op(
            "Download a node's line (streamed through this node)",
            ("200", "HistoryLines", "the file"), "BadRequest", "NotFound", operator=True,
            parameters=[node, key, *H.query_parameters("export")],
            description=same + " Passed on as it comes, never held whole; a cluster node's "
                               "is signed piece by piece and a piece wrongly signed is never "
                               "passed on. One that breaks on the way (altered, cut off, the "
                               "owning node failing) ends as an aborted response, never as a "
                               "complete one. At most 8 at a time through a node (429). "
                               "Audited here and there; a HEAD is a HEAD there (the headers, "
                               "nothing made, not audited)." + how),
            "responses": {"200": {"description": "the file", "content": {
                "application/octet-stream": {"schema": {"type": "string",
                                                        "format": "binary"}}}},
                **{c: {"$ref": f"#/components/responses/{n}"} for c, n in (
                    ("400", "BadRequest"), ("401", "Unauthorized"), ("403", "Forbidden"),
                    ("404", "NotFound"), ("413", "ReplyTooLarge"), ("429", "HistoryBusy"),
                    ("501", "Unavailable"), ("502", "BadGateway"),
                    ("503", "SetupIncomplete"), ("507", "InsufficientStorage"))}}}},
        "/history/nodes/{node}/{key}/verify": {"get": passed_on(op(
            "Check the hash chain of a node's line", ("200", "HistoryVerify", "the result"),
            "NotFound", parameters=[node, key],
            description=same + " It takes as long as the check there, minutes for a line of "
                               "several GB. A node of an older release may not answer in "
                               "time (502 timeout): its check goes on, and the line's `chain` "
                               "has the result." + how))},
    }


__all__ = ["CALLS", "HISTORY_CAP", "NodeCalls", "PEER_PATH", "all_nodes", "api_routes",
           "find_node", "local_search", "old_text", "openapi_paths", "openapi_schemas",
           "peer_answer", "routes", "search_query"]
