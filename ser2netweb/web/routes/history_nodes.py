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
    signed stream (engine/cluster.py STREAM_TYPE) that this node passes on as it comes and
    ends as broken when its end signature is wrong or missing;
  * a remote node: its REST API with the token Fleet updates keeps for it, over its pinned
    certificate (updates/fleetnet.py); its history is read only with a token that may
    read it there (the scope History: read; a token without scopes as its role allows),
    and a download is passed on as it comes.

Either way this node applies its own user's role too: a viewer here gets no content (an
event's bytes, a search in them, a download that holds them) even where the token could
read it; a node older than 3.6.0 answers "history needs 3.6 on <node>"; open-access
visitors (no login) see this node's history only. A download through this node is in its
audit log too (history_export / api_history_export, with the node).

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
import contextlib
import json
import re
import urllib.parse
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Optional

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from ...config import ROLES, history_key_kind, node_label
from ...engine import cluster as _cluster
from ...history import export as hx
from ...i18n import _
from . import history as H
from .common import Ctx, client_ip

if TYPE_CHECKING:
    from ...state import AppState

PEER_PATH = "/api/cluster/history"     # the peer-facing call (routes/cluster.py)
HISTORY_CAP = "history"                # a cluster node's cap: it answers PEER_PATH (3.6.0)
FEATURE = "traffic-history"            # a remote node's API feature: it has a history
OPS = ("lines", "line", "sessions", "events", "export", "verify", "search")
ROLE_FIELD, SCOPE_FIELD = "_actor_role", "_actor_scope"
PEER_TIMEOUT_S = 15.0                  # a cluster node's answer (a search reads <= 3 s)
QUERY_MAX = 4096                       # the query passed on, at most
REMOTE_REPLY_MAX = 8 * 1024 * 1024     # a remote node's history answer, at most
SEARCH_DEFAULT, SEARCH_MAX = 100, 1000
CONTENT_KEYS = ("hex", "text", "modbus", "can_id", "can_flags")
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
    status: str = "ok"          # ok | old | unreachable | forbidden | error
    detail: str = ""
    target: Optional[dict] = None    # a cluster node: its fetch target
    fleet: Any = None                # a remote node: its config.FleetNode

    def view(self) -> dict[str, Any]:
        return {"node": self.id, "name": self.name, "kind": self.kind, "addr": self.addr,
                "url": self.url, "version": self.version, "status": self.status,
                "detail": self.detail}


def old_text(name: str) -> str:
    """What a node too old for this says (English: the REST API's; the pages translate)."""
    return f"history needs 3.6 on {name}"


def _self_node(state: AppState) -> Node:
    from ... import __version__

    ip, port, scheme = state.cluster.advertised()
    return Node(id=state.config.instance_id, name=node_label(state.config.admin_ui),
                kind="self", addr=_cluster.peer_addr(ip, port), version=__version__)


async def all_nodes(state: AppState, who: H.Who) -> list[Node]:
    """This node, the cluster's nodes (while the cluster is on) and the remote nodes, each
    once (a node reached two ways is listed the first way); an open-access visitor (no
    login) this node only."""
    me = _self_node(state)
    nodes = [me]
    if who_anonymous(who):
        return nodes
    seen = {me.id}
    if state.config.cluster.active:
        targets = state.cluster.all_targets()
        payloads = await asyncio.gather(*[state.cluster.fetch_peer(t) for t in targets]) \
            if targets else []
        for t, data in zip(targets, payloads, strict=True):
            node = _peer_node(t, data)
            if node is None or node.id in seen:
                continue
            seen.add(node.id)
            nodes.append(node)
    fleet_nodes = list(state.config.fleet.nodes)
    looks = await asyncio.gather(*[state.fleet.look(n, fresh=False) for n in fleet_nodes]) \
        if fleet_nodes else []
    for fn, seen_now in zip(fleet_nodes, looks, strict=True):
        node = _remote_node(fn, seen_now)
        same = (seen_now.get("info") or {}).get("id") or ""
        if same and same in seen:
            continue
        if same:
            seen.add(same)
        nodes.append(node)
    return nodes


def _peer_node(t: dict, data: Optional[dict]) -> Optional[Node]:
    from .cluster import peer_caps

    nid = str((data or {}).get("id") or t.get("id") or "")
    addr = _cluster.peer_addr(t["ip"], t["port"])
    if not nid or not _NODE.fullmatch(nid):
        if data is None:   # (a manual node that never answered: no id to name it by)
            return None
        nid = re.sub(r"[^A-Za-z0-9_.-]", "", nid)[:64] or addr
    url = ""
    with contextlib.suppress(ValueError):
        url = _cluster.peer_url(t["scheme"], t["ip"], t["port"])
    node = Node(id=nid, name=str((data or {}).get("name") or t.get("name") or addr)[:64],
                kind="peer", addr=addr, url=url, target=t,
                version=str((data or {}).get("version") or "")[:40])
    if data is None:
        node.status, node.detail = "unreachable", "it does not answer the cluster's request"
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
    elif token.get("history") is False:
        node.status = "forbidden"
        node.detail = ("its token may not read the traffic history there: give it the scope "
                       "History: read on that node (Settings -> REST API token)")
    return node


async def find_node(state: AppState, who: H.Who, node_id: str) -> Optional[Node]:
    """The node `node_id` (as all_nodes names it), None when there is none or `who` may
    not read it. Asks only what it must: a remote node's look, the cluster node that names
    that id (the others only when none does: a manual one tells its id when asked)."""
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
    candidates = [t for t in targets if t.get("id") == node_id] or targets
    payloads = await asyncio.gather(*[state.cluster.fetch_peer(t) for t in candidates]) \
        if candidates else []
    for t, data in zip(candidates, payloads, strict=True):
        node = _peer_node(t, data)
        if node is not None and node.id == node_id:
            return node
    return None


def who_anonymous(who: H.Who) -> bool:
    """An open-access visitor (no login): this node's history only."""
    return not who.rest and who.label == "(no login)"


# ---------------------------------------------------------------------------- local calls
_CALLS: "weakref.WeakKeyDictionary[Any, H.HistoryCalls]" = weakref.WeakKeyDictionary()


def calls_of(state: AppState) -> H.HistoryCalls:
    """The history calls this module makes for this node (one set per app)."""
    calls = _CALLS.get(state)
    if calls is None:
        calls = _CALLS[state] = H.HistoryCalls(state)
    return calls


def sub_request(request: Request, key: str, query: str) -> Request:
    """`request` as one of routes/history.py's calls of the line `key` with `query`."""
    scope = dict(request.scope)
    scope["query_string"] = query.encode("latin-1", "replace")
    scope["path_params"] = {"key": key}
    return Request(scope, request.receive)


async def local_call(state: AppState, request: Request, who: H.Who, op: str, key: str,
                     query: str) -> Response:
    """One of routes/history.py's reading calls on this node, as `who`."""
    calls = calls_of(state)
    if op == "search":
        return JSONResponse(await local_search(state, query))
    if op == "lines":
        return JSONResponse({"lines": await overview_lines(state)})
    method = {"line": calls.line, "sessions": calls.sessions, "events": calls.events,
              "export": calls.export, "verify": calls.verify}[op]
    return await method(sub_request(request, key, query), who)


def last_archive(state: AppState, key: str) -> Optional[float]:
    """When the line's history last went to an archive destination (epoch seconds), None
    when it never did or there are none: the archive destinations' (#197)
    `state.archives.last_upload(key)`, once they are there."""
    fn = getattr(getattr(state, "archives", None), "last_upload", None)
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


async def local_search(state: AppState, query: str) -> dict[str, Any]:
    """The sessions of this node's lines that match (search_query; metadata only), newest
    first: {"sessions": [{key, label, line_kind, deleted, the session's fields,
    duration_s}], "truncated": more matched than the limit}. Raises ValueError."""
    f = search_query(query)
    items = await state.history.lines()

    def run() -> dict[str, Any]:
        found: list[dict[str, Any]] = []
        for item in items:
            key = item["key"]
            if f["line"] and key != f["line"]:
                continue
            try:
                table = state.history.reader(key).session_table()
            except (OSError, ValueError):
                continue
            for s in table.values():
                if not _matches(s, f):
                    continue
                row = {k: s.get(k) for k in _SESSION_FIELDS if k in s}
                row.update(key=key, label=item.get("label") or key,
                           line_kind=item.get("kind"), deleted=bool(item.get("deleted")))
                opened, closed = s.get("opened"), s.get("closed")
                row["duration_s"] = (round((closed - opened) / 1e9, 3)
                                     if opened is not None and closed is not None else None)
                found.append(row)
        found.sort(key=lambda r: (r.get("opened") or 0, r.get("sid") or 0), reverse=True)
        return {"sessions": found[:f["limit"]], "truncated": len(found) > f["limit"]}
    return await asyncio.to_thread(run)


# ---------------------------------------------------------------------------- remote calls
def _strip(event: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in event.items() if k not in CONTENT_KEYS}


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
    searching = any((q.get(k) or "").strip() for k in ("q", "qhex", "can_id"))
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
            (SCOPE_FIELD, scope)]


def actor_of(who: H.Who) -> str:
    """The acting user sent to a cluster node (its audit log names them as this node's)."""
    return who.label or who.user or "?"


async def node_json(state: AppState, node: Node, who: H.Who, op: str, key: str,
                    query: str) -> tuple[int, Any]:
    """A reading call (not a download) on another node: (status, its JSON answer as `who`
    may see it here)."""
    if node.status == "old":
        return 501, {"error": "old_node", "detail": old_text(node.name)}
    if node.status == "forbidden":
        return 403, {"error": "forbidden", "detail": node.detail}
    if node.status != "ok":
        return 502, {"error": "unreachable", "detail": node.detail or "it does not answer"}
    if node.kind == "peer" and node.target is not None:
        data = await state.cluster.post_peer(node.target, PEER_PATH,
                                             _peer_fields(op, key, query, who),
                                             timeout=PEER_TIMEOUT_S, actor=actor_of(who),
                                             signed=True)
        if not isinstance(data, dict) or not isinstance(data.get("status"), int):
            return 502, {"error": "unreachable",
                         "detail": f"{node.name} did not answer (signed) for its history"}
        status, body = data["status"], data.get("body")
    else:
        from ...updates.fleetnet import NodeError

        try:
            r = await state.fleet.get(node.fleet, _remote_path(op, key, query),
                                      limit=REMOTE_REPLY_MAX)
        except NodeError as e:
            return 502, {"error": "unreachable", "detail": str(e)}
        status, body = r.status, r.data
        if status == 403:
            body = {"error": "forbidden", "detail": "its token may not read this there"
                    + (f": {body.get('detail')}" if isinstance(body, dict) and
                       body.get("detail") else "")}
        if op == "lines" and status == 200 and isinstance(body, dict):
            nodes = body.get("nodes") or []
            body = {"lines": (nodes[0].get("lines") or []) if nodes and isinstance(
                nodes[0], dict) else []}
    return status, strip_content(op, body, who)


async def node_export(state: AppState, node: Node, who: H.Who, key: str,
                      query: str) -> Response:
    """A download of another node's line, passed on as it comes."""
    if node.status != "ok":
        status, body = await node_json(state, node, who, "export", key, query)
        return JSONResponse(body, status_code=status)
    if node.kind == "peer" and node.target is not None:
        status, data, stream = await state.cluster.open_stream(
            node.target, PEER_PATH, _peer_fields("export", key, query, who),
            actor=actor_of(who))
        if stream is None:
            if not isinstance(data, dict) or not isinstance(data.get("status"), int):
                return H._error(502, "unreachable",
                                f"{node.name} did not answer (signed) for its history")
            return JSONResponse(data.get("body"), status_code=data["status"])
        head = stream.head
        media = str(head.get("media_type") or "application/octet-stream")
        disposition = str(head.get("disposition") or "")
        read, close = stream.read, stream.close
    else:
        from ...updates.fleetnet import NodeError

        try:
            remote = await state.fleet.stream(node.fleet, _remote_path("export", key, query))
        except NodeError as e:
            return H._error(502, "unreachable", str(e))
        if remote.status != 200:
            body = remote.data if isinstance(remote.data, dict) else {
                "error": "failed", "detail": f"HTTP {remote.status}"}
            return JSONResponse(body, status_code=remote.status if remote.status in (
                400, 403, 404, 501) else 502)
        media = remote.headers.get("content-type") or "application/octet-stream"
        disposition = remote.headers.get("content-disposition") or ""

        def read() -> Optional[bytes]:
            return remote.read() or None
        close = remote.close
    name = _filename(disposition) or hx.filename(key, "text", None, None, False)
    state.audit(who.ip, ("api_" if who.rest else "") + "history_export",
                f"{node.name}: {key} {_shown(query)}", user=who.label)
    return StreamingResponse(_relay(state, node, read, close),
                             media_type=_media(media),
                             headers={"Content-Disposition": H._disposition(name),
                                      "X-Content-Type-Options": "nosniff"})


async def _relay(state: AppState, node: Node, read: Callable[[], Optional[bytes]],
                 close: Callable[[], None]) -> AsyncIterator[bytes]:
    """The pieces of another node's download as they come (each read in a worker thread);
    one that breaks (cut off, its signature wrong) ends this one as broken too."""
    try:
        while True:
            piece = await asyncio.to_thread(read)
            if not piece:
                break
            yield piece
    except OSError as e:
        state.log(f"WARNING: history download from {node.name} broke off: {e}")
        raise
    finally:
        # (at once, also when the client went away: closing the connection ends the read
        # under way in its thread and the download on the other node)
        with contextlib.suppress(Exception):
            close()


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
class NodeCalls:
    """The calls of the module docstring (REST and web UI), for `who`."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    async def overview(self, request: Request, who: H.Who) -> Response:
        local = request.query_params.get("nodes") == "local"
        nodes = [_self_node(self.state)] if local else await all_nodes(self.state, who)

        async def one(node: Node) -> dict[str, Any]:
            out = node.view()
            if node.kind == "self":
                out["lines"] = await overview_lines(self.state)
                return out
            status, body = await node_json(self.state, node, who, "lines", "", "")
            if status == 200 and isinstance(body, dict):
                out["lines"] = [x for x in body.get("lines") or [] if isinstance(x, dict)]
            else:
                out["lines"] = []
                if node.status == "ok":
                    out["status"] = "forbidden" if status == 403 else "error"
                    out["detail"] = str((body or {}).get("detail") or f"HTTP {status}") \
                        if isinstance(body, dict) else f"HTTP {status}"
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

        async def one(node: Node) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            view = node.view()
            if node.kind == "self":
                body: Any = await local_search(self.state, query)
                status = 200
            else:
                status, body = await node_json(self.state, node, who, "search", "", query)
            if status != 200 or not isinstance(body, dict):
                if view["status"] == "ok":
                    view["status"] = "forbidden" if status == 403 else "error"
                    view["detail"] = str(body.get("detail") or f"HTTP {status}") \
                        if isinstance(body, dict) else f"HTTP {status}"
                return view, []
            rows = [dict(r, node=node.id, node_name=node.name, node_kind=node.kind)
                    for r in body.get("sessions") or [] if isinstance(r, dict)]
            view["count"], view["truncated"] = len(rows), bool(body.get("truncated"))
            return view, rows
        results = await asyncio.gather(*[one(n) for n in nodes])
        rows = [r for _v, part in results for r in part]
        rows.sort(key=lambda r: (r.get("opened") or 0, r.get("sid") or 0), reverse=True)
        return JSONResponse({"sessions": rows[:f["limit"]],
                             "truncated": len(rows) > f["limit"] or any(
                                 v.get("truncated") for v, _p in results),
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
            return H._error(404, "not_found", "no such node" + (
                " (open access: this node only)" if who_anonymous(who) else ""))
        query = _query(request)
        if node.kind == "self":
            return await local_call(self.state, request, who, op, key, query)
        if content_refused(op, query, who):
            return H._forbidden_content(who)
        if op == "export":
            return await node_export(self.state, node, who, key, query)
        status, body = await node_json(self.state, node, who, op, key, query)
        return JSONResponse(body, status_code=status)


def _query(request: Request, drop: tuple[str, ...] = ()) -> str:
    items = [(k, v) for k, v in request.query_params.multi_items() if k not in drop]
    return urllib.parse.urlencode(items)[:QUERY_MAX]


# ---------------------------------------------------------------------------- peer-facing
async def peer_answer(state: AppState, request: Request, auth: Any, form: Any, actor: str,
                      reply: Callable[..., Response]) -> Response:
    """POST /api/cluster/history (routes/cluster.py, signed only): one of the calls above
    on this node, for a cluster node's user (`actor`: the audit log's
    "cluster-peer:NODE/USER"), with the role it says (`_actor_role`; a token's History:
    read in `_actor_scope`): this node's role rules apply to them. JSON answers go back
    signed as {"status", "body"} (a 403 of a call is no refusal of the request); a
    download as a signed stream (engine/cluster.py STREAM_TYPE)."""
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
    try:
        resp = await local_call(state, request, who, op, key, query)
    except ValueError as e:
        return reply(auth, {"status": 400, "body": {"error": "validation",
                                                    "detail": str(e)}})
    if isinstance(resp, StreamingResponse):
        signer = state.cluster.stream_signer(auth)
        if signer is None:
            return reply(auth, {"status": 403, "body": {"error": "forbidden",
                                                        "detail": "signed requests only"}})
        return StreamingResponse(_framed(resp, signer), media_type=_cluster.STREAM_TYPE,
                                 headers={_cluster.AUTH_HEADER: _cluster.AUTH_SCHEME})
    try:
        body = json.loads(bytes(resp.body).decode("utf-8")) if resp.body else None
    except (ValueError, UnicodeDecodeError):
        body = None
    return reply(auth, {"status": resp.status_code, "body": body})


async def _framed(resp: StreamingResponse, signer: Any) -> AsyncIterator[bytes]:
    """A download of this node as a signed stream for the cluster node that asked: its
    head, its pieces as they come (a keep-alive frame while there is nothing for a
    while), the end signature."""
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
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()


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
        problem = ""
        if node.status == "old":
            problem = _("History needs 3.6 on {0}.").format(node.name)
        elif node.status == "forbidden":
            problem = _("This node’s token for {0} may not read its traffic history: give it "
                        "the scope History: read there (Settings → REST API token).").format(
                            node.name)
        elif node.status != "ok":
            problem = _("{0} does not answer: {1}").format(node.name, node.detail)
        else:
            status, body = await node_json(state, node, who, "line", key, "")
            if status == 200 and isinstance(body, dict):
                line = body
            elif status == 404:
                return HTMLResponse(_("There is no traffic history of that mapping or CAN "
                                      "bus."), status_code=404)
            else:
                problem = _("{0} did not answer for the history: {1}").format(
                    node.name, (body or {}).get("detail") if isinstance(body, dict)
                    else f"HTTP {status}")
        label = str((line or {}).get("label") or kind[1])
        content = who.content and (line or {}).get("content", True) is not False
        line_kind = "can" if key.startswith("c-") else "mapping"
        modbus = str((line or {}).get("modbus") or ("" if line_kind == "can" else "option"))
        history = {"key": key, "label": label, "kind": line_kind, "content": content,
                   "is_admin": False, "modbus": modbus if modbus in ("always", "option", "")
                   else "option", "encoding": str((line or {}).get("encoding") or "utf-8"),
                   "formats": [{"name": f.name, "title": f.title}
                               for f in hx.formats_for(line_kind, content)],
                   "default_mb": state.config.history.default_mb, "max_mb": 0,
                   "page": H.EVENTS_DEFAULT, "remote": True,
                   "api": "/api/history/nodes/" + urllib.parse.quote(node.id, safe=":")
                          + "/" + key,
                   "node": node.id, "node_name": node.name}
        shown = {"key": key, "label": label, "kind": line_kind,
                 "deleted": bool((line or {}).get("deleted")), "id": kind[1]}
        return ctx.render(request, "history.html", line=shown, history=history,
                          remote=node.view(), problem=problem,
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
                                                          "Fleet updates"},
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["self", "peer", "remote"]},
                "addr": {"type": "string"}, "url": {"type": "string"},
                "version": {"type": "string"},
                "status": {"type": "string", "enum": ["ok", "old", "unreachable",
                                                      "forbidden", "error"],
                           "description": "old: a release before 3.6.0 (\"history needs 3.6 "
                                          "on <node>\"); forbidden: its token may not read "
                                          "the history there"},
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
            "nodes": {"type": "array", "items": {"allOf": [
                {"$ref": "#/components/schemas/HistoryNode"},
                {"type": "object", "properties": {"count": {"type": "integer"},
                                                  "truncated": {"type": "boolean"}}}]}}}},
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
           "remote node of Fleet updates with the token kept for it, which must be able to "
           "read the history there (History: read). This node applies the calling token's "
           "role too: a viewer token gets no traffic. A node before 3.6.0: 501 old_node "
           "(\"history needs 3.6 on <node>\"); one that does not answer: 502. Feature "
           "`history-fleet`.")
    same = " As the same call of this node's lines (/history/{key}/...)."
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
        "/history/nodes/{node}": {"get": op(
            "A node's lines", ("200", "HistoryLines", "its lines"), "NotFound",
            parameters=[node], description=how.strip())},
        "/history/nodes/{node}/{key}": {"get": op(
            "A line of a node", ("200", "HistoryLine", "the line"), "NotFound",
            parameters=[node, key], description=same + how)},
        "/history/nodes/{node}/{key}/sessions": {"get": op(
            "The sessions of a node's line", ("200", "HistorySessions", "newest first"),
            "BadRequest", "NotFound", parameters=[node, key], description=same + how)},
        "/history/nodes/{node}/{key}/events": {"get": op(
            "The events of a node's line", ("200", "HistoryEvents", "a page"), "BadRequest",
            "NotFound", operator=True, parameters=[node, key], description=same + how)},
        "/history/nodes/{node}/{key}/export": {"get": {**op(
            "Download a node's line (streamed through this node)",
            ("200", "HistoryLines", "the file"), "BadRequest", "NotFound", operator=True,
            parameters=[node, key],
            description=same + " Passed on as it comes, never held whole; one from a cluster "
                               "node that is cut off or not signed ends broken. Audited here "
                               "and there." + how),
            "responses": {"200": {"description": "the file", "content": {
                "application/octet-stream": {"schema": {"type": "string",
                                                        "format": "binary"}}}},
                **{c: {"$ref": f"#/components/responses/{n}"} for c, n in (
                    ("400", "BadRequest"), ("401", "Unauthorized"), ("403", "Forbidden"),
                    ("404", "NotFound"))}}}},
        "/history/nodes/{node}/{key}/verify": {"get": op(
            "Check the hash chain of a node's line", ("200", "HistoryVerify", "the result"),
            "NotFound", parameters=[node, key], description=same + how)},
    }


__all__ = ["CALLS", "HISTORY_CAP", "NodeCalls", "PEER_PATH", "all_nodes", "api_routes",
           "find_node", "local_search", "old_text", "openapi_paths", "openapi_schemas",
           "peer_answer", "routes", "search_query"]
