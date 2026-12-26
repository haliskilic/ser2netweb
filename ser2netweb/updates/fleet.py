"""The Fleet updates page (3.5.0; AppState.fleet): this node, the LAN cluster's nodes and the
remote nodes an admin added (config.json's fleet section, config.FleetNode), what each runs
and what its update check found, and an admin's actions on several of them at once.

Two transports, one view:
  * this node: its own UpdateChecker;
  * a cluster node: the signed cluster calls, as the cluster panel and a fleet rollout make
    them - its /api/cluster/local (shared with the fleet view), and, on a node of 3.5.0 or
    later whose admin lets other nodes manage its updates (updates.allow_peer_install;
    "updates": {"peer_manage": true} and the cap "fleet"), POST /api/cluster/update/check
    and /api/cluster/update/approve; the install request of a rollout
    (/api/cluster/update/install) for Install;
  * a remote node: its REST API (updates/fleetnet.py: the certificate an admin confirmed,
    plain HTTP only for a node marked as on a trusted network), with the token kept for it:
    GET /api/v1/info and /api/v1/updates; with a token that may install (the scope
    "Fleet: monitor and update", or an admin's token) and unless it was added "monitor
    only", POST /api/v1/updates (check now), /api/v1/updates/approve and /install.

A node's key on the page, in the REST API and in a rollout: this node's and a cluster
node's instance id, rollout.REMOTE + its id for a remote node.

Actions (act()): refresh, check, approve, install - every node chosen at once (at most
PARALLEL at a time), this node last for an install; each node's result is kept (status())
until the next action, and the action is in the audit log (fleet_check, fleet_approve,
fleet_install: who, the version, each node's result). Roll out = a fleet rollout
(updates/rollout.py: one node first, then a few at a time, stop at the first failure) that
takes remote nodes too.

The subnet scan (scan_start(): an admin's, a range of at most a /24 of this site's own
network, a few ports) asks GET /api/v1/health of every address (updates/fleetnet.py) and
lists what answers like ser2netweb; it is in the audit log (fleet_scan), never automatic.
Credentials an admin gives to have a token made on a node (enroll()) go to that node once,
over the connection its confirmed certificate protects, and are never kept or logged.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import copy
import functools
import hashlib
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from .. import i18n
from ..engine.cluster import peer_addr
from . import fleetnet
from . import howto as _howto
from .fleetnet import NodeError
from .rollout import AUDIT_MAX, CAP, PEER_PATH, REMOTE, names_in, offers, read_updates
from .service import InstallRefused
from .version import parse

ACTIONS = ("refresh", "check", "approve", "install")
RESULT_STATES = ("waiting", "running", "ok", "skipped", "failed")
PARALLEL = 8                # nodes asked at a time
HISTORY_PARALLEL = 4        # requests for remote nodes' traffic history at a time (3.6.0:
#                             web/routes/history_nodes.py) - a gate and threads of their
#                             own, so they never wait in front of this page's requests
FRESH_S = 15.0              # a remote node's answers are reused this long by the page
CHECK_PATH = "/api/cluster/update/check"       # (a cluster node's, signed; 3.5.0)
APPROVE_PATH = "/api/cluster/update/approve"
PEER_CAP = "fleet"          # the cap of a cluster node that has them
STATUSES = ("ok", "unreachable", "token-refused", "tls-changed", "tls-unconfirmed",
            "plain-http", "not-ser2netweb", "error")
_TEXT_MAX = 300


class FleetRefused(Exception):
    """Why an admin's request was not done (the text: English). `code`: "invalid",
    "exists", "full", "not-found", "busy", "plain-http", "tls-unconfirmed" /
    "tls-mismatch" (`fingerprint`: the certificate the node presents, `ca_valid`),
    "unreachable", "token-refused", "not-ser2netweb", "credentials", "too-many", "old",
    "forbidden", "scan", "save-failed" (config.json could not be written: nothing
    changed)."""

    def __init__(self, code: str, text: str, *, fingerprint: str = "",
                 ca_valid: bool = False) -> None:
        super().__init__(text)
        self.code = code
        self.fingerprint = fingerprint
        self.ca_valid = ca_valid


def _text(value: Any, limit: int = _TEXT_MAX) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _obj(value: Any) -> dict[str, Any]:
    """`value` when it is a JSON object, else {}."""
    return value if isinstance(value, dict) else {}


def _not_saved(e: Exception, missing: bool = False) -> FleetRefused:
    """Why a change of the nodes was not saved (ConfigError); `missing`: the node it is
    about is not there."""
    from ..config import ConfigWriteError

    code = "save-failed" if isinstance(e, ConfigWriteError) else \
        "not-found" if missing else "invalid"
    return FleetRefused(code, str(e))


def _askable(url: str) -> str:
    """`url`, when a request can be made to it (fleetnet.where()); else FleetRefused
    ("invalid")."""
    try:
        fleetnet.where(url)
    except NodeError as e:
        raise FleetRefused("invalid", str(e)) from None
    return url


def token_problem(token: str) -> str:
    """Why this can't be a node's REST API token ("" when it can), in English."""
    if not token or len(token) > 512 or any(not 33 <= ord(c) <= 126 for c in token):
        return "the node's REST API token is needed (printable characters, no spaces)"
    return ""


def addr_of(url: str) -> str:
    """host:port of a node's address, as the page shows it."""
    try:
        w = fleetnet.where(url)
    except NodeError:
        return url[:80]
    return peer_addr(w.host, w.port)


def summary_of(status: Any, *, can_install: bool) -> dict[str, Any]:
    """A remote node's GET /api/v1/updates as the "updates" of a cluster node's
    /api/cluster/local (UpdateChecker.summary, read by rollout.read_updates): the same
    page and the same rollout for both. `can_install`: this node may install there (added
    "may install", with a token that can)."""
    st = _obj(status)
    inst = _obj(st.get("install"))
    auto = _obj(inst.get("auto"))
    latest = _obj(st.get("latest"))
    last = inst.get("last") if isinstance(inst.get("last"), dict) else None
    ring = st.get("ring") or _obj(auto.get("ring")).get("ring") or ""
    active = st.get("mode") not in (None, "off")
    return read_updates({
        "mode": st.get("mode"), "state": st.get("state"), "latest": latest.get("version"),
        "kind": latest.get("kind"), "install": inst.get("state"), "auto": auto.get("state"),
        "restarts": inst.get("restarts") is True,
        "approval": auto.get("state") == "approval-needed",
        "last": {"id": "", "to": last.get("version"), "state": last.get("state"),
                 "at": last.get("at")} if isinstance(last, dict) else None,
        "peer_install": can_install and active and inst.get("available") is True
        and inst.get("restarts") is True,
        "peer_manage": can_install and active,
        "ring": ring, "ring_wait_days": st.get("ring_wait_days"),
        "how": st.get("how") if inst.get("available") is not True
        or inst.get("restarts") is not True else None})


class Fleet:
    """AppState.fleet: the page's view and actions (the module docstring). `clock` and
    `offload` (the blocking requests, worker threads) are what tests replace."""

    def __init__(self, state: Any, clock: Callable[[], float] = time.time) -> None:
        self.state = state
        self.clock = clock
        # the blocking requests run in a pool of their own (not the shared default one,
        # where serial ports are opened and config.json is saved); each ends by its
        # deadline (fleetnet.DEADLINE_S)
        self.offload: Callable[..., Awaitable[Any]] = self._offload
        self._pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._seen: dict[str, dict[str, Any]] = {}       # remote id -> its last answers
        self._looking: dict[str, asyncio.Task] = {}      # remote id -> the look under way
        # remote id -> the installation a rollout asked it for: {"version", "at" (as
        # ask_install answered), "last": its last installation before that}
        self._asked: dict[str, dict[str, Any]] = {}
        self._peer_seen: dict[str, float] = {}           # cluster node id -> last answer
        self._action: Optional[dict[str, Any]] = None
        self._task: Optional[asyncio.Task] = None
        self._starting = False                           # act() looks at the nodes first
        self._scan: Optional[dict[str, Any]] = None
        self._scan_task: Optional[asyncio.Task] = None
        self._gate: Optional[asyncio.Semaphore] = None
        self._history_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._history_gate: Optional[asyncio.Semaphore] = None

    async def _offload(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        if self._pool is None:
            self._pool = concurrent.futures.ThreadPoolExecutor(
                max_workers=PARALLEL + 2, thread_name_prefix="fleet-http")
        return await asyncio.get_running_loop().run_in_executor(
            self._pool, functools.partial(fn, *args, **kwargs))

    async def _history(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """fn(*args) for a remote node's traffic history: HISTORY_PARALLEL at a time, in
        threads of their own (never this page's gate and threads)."""
        if self._history_gate is None:
            self._history_gate = asyncio.Semaphore(HISTORY_PARALLEL)
        async with self._history_gate:
            if self._history_pool is None:
                self._history_pool = concurrent.futures.ThreadPoolExecutor(
                    max_workers=HISTORY_PARALLEL, thread_name_prefix="fleet-history")
            return await asyncio.get_running_loop().run_in_executor(
                self._history_pool, functools.partial(fn, *args, **kwargs))

    # ------------------------------------------------------------------ remote nodes
    @property
    def nodes(self) -> list[Any]:
        return list(self.state.config.fleet.nodes)

    def node(self, node_id: str) -> Any:
        return self.state.config.fleet.get(node_id)

    def _limit(self) -> asyncio.Semaphore:
        if self._gate is None:
            self._gate = asyncio.Semaphore(PARALLEL)
        return self._gate

    async def _call(self, node: Any, method: str, path: str,
                    body: Optional[dict] = None, limit: int = fleetnet.REPLY_MAX,
                    headers: Optional[dict[str, str]] = None,
                    wait: Optional[float] = None) -> fleetnet.Reply:
        """One REST call to a remote node (fleetnet.call, in a worker thread). `wait`: a
        longer wait for its answer (a check of its sources)."""
        more = {"wait": wait} if wait is not None else {}
        async with self._limit():
            return await self.offload(fleetnet.call, node.url, method, path, token=node.token,
                                      pin=node.tls_sha256, plain_ok=node.plain_http_trusted,
                                      body=body, limit=limit, headers=headers, **more)

    async def get(self, node: Any, path: str, limit: int = fleetnet.REPLY_MAX,
                  headers: Optional[dict[str, str]] = None,
                  method: str = "GET") -> fleetnet.Reply:
        """GET a path of a remote node's REST API with its token (3.6.0: its traffic
        history, web/routes/history_nodes.py; _history: a gate and threads of its own): its
        answer, read up to `limit`; `headers`: X-Ser2net-* ones (fleetnet._extra). Raises
        NodeError."""
        return await self._history(fleetnet.call, node.url, method, path, token=node.token,
                                   pin=node.tls_sha256, plain_ok=node.plain_http_trusted,
                                   limit=limit, headers=headers)

    async def head(self, node: Any, path: str,
                   headers: Optional[dict[str, str]] = None) -> fleetnet.Reply:
        """HEAD of a download of a remote node (its status and headers: Reply.headers), as
        get(). Raises NodeError."""
        return await self.get(node, path, headers=headers, method="HEAD")

    async def stream(self, node: Any, path: str,
                     headers: Optional[dict[str, str]] = None) -> fleetnet.Stream:
        """GET a path of a remote node's REST API whose answer is a download, read as it
        comes (fleetnet.open_stream, opened as get()'s; the caller reads and closes it).
        Raises NodeError."""
        return await self._history(fleetnet.open_stream, node.url, path, token=node.token,
                                   pin=node.tls_sha256, plain_ok=node.plain_http_trusted,
                                   headers=headers, read_timeout=fleetnet.STREAM_READ_S)

    async def look(self, node: Any, fresh: bool = True) -> dict[str, Any]:
        """What a remote node says now (or said within FRESH_S, unless `fresh`): its
        GET /api/v1/info and /api/v1/updates, and what its token may do there. One look at
        a node at a time. (An answer from the future: the clock was set back since.)"""
        seen = self._seen.get(node.id)
        if not fresh and seen is not None and 0 <= self.clock() - seen["at"] < FRESH_S \
                and seen.get("url") == node.url:
            return seen
        task = self._looking.get(node.id)
        if task is None:
            task = asyncio.ensure_future(self._look(node))
            self._looking[node.id] = task
            node_id = node.id

            def done(_t: asyncio.Future) -> None:
                self._looking.pop(node_id, None)
                if self.node(node_id) is None:   # (removed meanwhile)
                    self._seen.pop(node_id, None)
            task.add_done_callback(done)
        return await asyncio.shield(task)

    async def _look(self, node: Any) -> dict[str, Any]:
        before = self._seen.get(node.id) or {}
        out: dict[str, Any] = {"at": self.clock(), "url": node.url, "status": "ok",
                               "detail": "", "fingerprint": "", "tls": "", "info": None,
                               "updates": None, "token": None,
                               "ok_at": before.get("ok_at")}
        try:
            info = await self._call(node, "GET", "/api/v1/info")
            out["fingerprint"], out["tls"] = info.fingerprint, info.tls
            if info.status == 403:
                raise NodeError("token-refused", "the node refused the token (403)",
                                status=403)
            if info.status != 200 or not isinstance(info.data, dict) \
                    or not isinstance(info.data.get("version"), str):
                raise NodeError("not-ser2netweb", f"GET /api/v1/info answered {info.status}"
                                if info.status != 200 else "not a ser2netweb answer",
                                status=info.status)
            features = info.data.get("features")
            out["info"] = {"version": _text(info.data["version"], 40),
                           "api": _text(info.data.get("api"), 20),
                           "name": _text(info.data.get("name"), 64),
                           "id": _text(info.data.get("id"), 64),
                           "features": [f for f in features if isinstance(f, str)][:64]
                           if isinstance(features, list) else []}
            out["token"] = await self._token_power(node, info.data, before)
            upd = await self._call(node, "GET", "/api/v1/updates")
            if upd.status == 200 and isinstance(upd.data, dict):
                out["updates"] = upd.data
            elif upd.status != 404:   # (a node before 3.3.0 has no update check)
                raise NodeError("http", f"GET /api/v1/updates answered {upd.status}",
                                status=upd.status)
            out["ok_at"] = self.clock()
        except NodeError as e:
            out["status"] = e.code if e.code in STATUSES else "error"
            out["detail"] = _text(str(e))
            out["fingerprint"] = e.fingerprint or out["fingerprint"]
        except Exception as e:  # (one node's odd answer must not hide the others)
            out["status"], out["detail"] = "error", _text(f"{type(e).__name__}: {e}")
            self.state.log(f"WARNING: fleet: the answer of {node.name} ({addr_of(node.url)}) "
                           f"could not be read: {out['detail']}")
        self._seen[node.id] = out
        return out

    async def _token_power(self, node: Any, info: dict[str, Any],
                           before: dict[str, Any]) -> dict[str, Any]:
        """What the node's token may do there: {"role", "scope", "scopes" (every scope it
        has: 3.6.0 says them, an older node its one scope), "install" (check, approve and
        install updates), "history" (read the traffic history there: only with the scope
        "History: read" - not a token without scopes, whatever its role), "full" (an
        admin's token: more than the page needs)}. A node of 3.5.0 or later says it in
        /api/v1/info ("caller"); an older one is asked GET /api/v1/updates/rollout, which
        only an admin's token may read (once, until the token changes)."""
        caller = info.get("caller")
        if isinstance(caller, dict):
            role = str(caller.get("role")) if caller.get("role") in (
                "viewer", "operator", "admin") else "viewer"
            scope = _text(caller.get("scope"), 32)
            raw = caller.get("scopes")
            scopes = [_text(s, 32) for s in raw if isinstance(s, str)][:16] \
                if isinstance(raw, list) else ([scope] if scope else [])
            return {"role": role, "scope": scope, "scopes": scopes,
                    "install": "fleet-update" in scopes or (role == "admin" and not scopes),
                    "history": "history-read" in scopes,
                    "full": role == "admin" and not scopes}
        which = hashlib.sha256(node.token.encode()).hexdigest()[:16]   # (not the token)
        kept = before.get("token")
        if isinstance(kept, dict) and kept.get("for") == which:
            return kept
        r = await self._call(node, "GET", "/api/v1/updates/rollout")
        admin = r.status == 200
        return {"role": "admin" if admin else "viewer", "scope": "", "scopes": [],
                "install": admin, "history": False, "full": admin, "for": which}

    def can_install(self, node: Any, seen: Optional[dict[str, Any]]) -> bool:
        """May this node check, approve and install there? (Added "may install", and its
        token can.)"""
        token = (seen or {}).get("token") or {}
        return bool(node.may_install and token.get("install"))

    def _remote_row(self, node: Any, seen: dict[str, Any]) -> dict[str, Any]:
        """A remote node as a rollout and the page see it (Rollout.peer's shape)."""
        info = seen.get("info") or {}
        online = seen.get("status") == "ok"
        upd = seen.get("updates")
        features = info.get("features") or []
        return {"id": REMOTE + node.id, "name": node.name, "self": False, "remote": node.id,
                "addr": addr_of(node.url), "url": node.url, "online": online,
                "signed": True, "version": info.get("version", "") if online else "",
                # (it installs what its admin's Install would: 3.3.0 and later)
                "caps": [CAP] if online and "update-install" in features else [],
                "updates": summary_of(upd, can_install=self.can_install(node, seen))
                if online and upd is not None else {},
                "may_install": bool(node.may_install),
                "token_install": bool((seen.get("token") or {}).get("install")),
                "instance": info.get("id", ""), "target": None}

    async def rollout_rows(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Every remote node as a row of Rollout.survey() (asked now when `fresh`)."""
        nodes = self.nodes
        seen = await asyncio.gather(*[self.look(n, fresh) for n in nodes]) if nodes else []
        return [self._remote_row(n, s) for n, s in zip(nodes, seen, strict=True)]

    async def payload(self, node_id: str) -> Optional[dict[str, Any]]:
        """A remote node now, as a rollout waits for it: {"id", "version", "updates"} (its
        /api/cluster/local's shape), None when it does not answer (it restarts)."""
        node = self.node(node_id)
        if node is None:
            return None
        seen = await self.look(node, fresh=True)
        if seen.get("status") != "ok" or seen.get("updates") is None:
            return None
        updates = summary_of(seen["updates"], can_install=self.can_install(node, seen))
        self._since_asked(node.id, updates)
        return {"id": REMOTE + node.id, "version": (seen.get("info") or {}).get("version", ""),
                "updates": updates}

    def _since_asked(self, node_id: str, updates: dict[str, Any]) -> None:
        """A rollout takes a node's last installation for the one it asked for when it is
        not older than the request. The request's time is the answer's Date header, which a
        reverse proxy sets by its own clock, the installation's is the node's: so an entry
        that was not there before the request counts as made after it, and the one that was
        is left out."""
        asked, last = self._asked.get(node_id), updates.get("last")
        if asked is None or last is None or last["to"] != asked["version"]:
            return
        if last == asked["last"]:
            updates["last"] = None
        else:
            last["at"] = max(last["at"] or 0.0, asked["at"])

    async def ask_install(self, node_id: str, version: str, *, force: bool,
                          by: str) -> Optional[dict[str, Any]]:
        """A rollout asks a remote node to install `version` (its REST API: a check first
        when its check does not offer it yet, then POST /api/v1/updates/install). The
        answer as a cluster node's install request has it: {"ok": true, "at": its clock},
        {"ok": false, "error", "detail", "busy"?}, None when it does not answer."""
        node = self.node(node_id)
        if node is None:
            return None
        seen = await self.look(node, fresh=True)
        if seen.get("status") != "ok":
            return None
        if not self.can_install(node, seen):
            return {"ok": False, "error": "not-allowed",
                    "detail": "added monitor only, or its token may not install updates"}
        try:
            if offers(summary_of(seen.get("updates"), can_install=True)) != version:
                await self._call(node, "POST", "/api/v1/updates", {},
                                 wait=fleetnet.CHECK_S)
            body = {"version": version, "force": force}
            # (as a cluster node's: live changes not saved as default don't hold it up)
            r = await self._call(node, "POST", "/api/v1/updates/install",
                                 {**body, "drop_live": True}, wait=fleetnet.DEADLINE_S)
            if r.status == 400 and "drop_live" in str(_obj(r.data).get("detail")):
                # (a node before 3.12.1 does not know it)
                r = await self._call(node, "POST", "/api/v1/updates/install", body,
                                     wait=fleetnet.DEADLINE_S)
        except NodeError:
            return None
        data = r.data if isinstance(r.data, dict) else {}
        if r.status in (200, 202):
            at = r.date if r.date is not None else self.clock() - 5.0
            self._asked[node.id] = {"version": version, "at": at, "last": summary_of(
                seen.get("updates"), can_install=True)["last"]}
            return {"ok": True, "at": at}
        code = {"busy": "busy", "not_found": "not-found", "approval_needed": "approval-needed",
                "updates_off": "off", "not_installable": "not-installable",
                "forbidden": "not-allowed"}.get(str(data.get("error")), "refused")
        return {"ok": False, "error": code,
                "detail": _text(data.get("detail")) or f"HTTP {r.status}",
                **({"busy": [_text(b) for b in data["busy"] if isinstance(b, str)][:20]}
                   if isinstance(data.get("busy"), list) else {})}

    # ------------------------------------------------------------------ the page's view
    async def survey(self, fresh: bool = False) -> list[dict[str, Any]]:
        """The page's rows: this node, the cluster's nodes (while the cluster is on), the
        remote nodes; each a rollout row (Rollout.survey) with what the page shows."""
        rows = await self.state.rollout.survey(fresh=fresh, remote=True)
        now = self.clock()
        # (a node whose id is not known is no other one's)
        ids = {r["id"]: r for r in rows if not r.get("remote") and r["id"]}
        out = []
        for r in rows:
            view = dict(r)
            view.pop("target", None)
            if r["self"]:
                view.update(self._self_extras())
                view["seen_at"] = now
            elif r.get("remote"):
                node = self.node(r["remote"])
                if node is None:   # (removed while the nodes were asked)
                    continue
                seen = self._seen.get(r["remote"]) or {}
                view.update(self._remote_extras(node, seen))
                same = ids.get(r.get("instance") or "")
                if same is not None:
                    view["same_as"], view["same_self"] = same["name"], bool(same["self"])
            else:
                if r["online"] and r["id"]:
                    self._peer_seen[r["id"]] = now
                view.update(self._peer_extras(r))
            view["key"] = r["id"] or ""
            view["can"] = self._can(view)
            out.append(view)
        return out

    def _self_extras(self) -> dict[str, Any]:
        updates = self.state.updates
        s = updates.settings
        inst = updates.install_status(public=False)
        offered = updates.offered()
        version = str(((offered or {}).get("latest") or {}).get("version") or "")
        how = None
        if version and offered is not None and offered.get("state") != "rejected" and not (
                inst.get("available") and inst.get("restarts")):
            h = _howto.howto(version, service_name=getattr(self.state, "service_name", ""))
            how = {"kind": h.kind, "label": h.label, "commands": list(h.commands)}
        # (self_update: its installer installs a release; restarts: and restarts by itself)
        return {"kind": "self", "status": "ok", "detail": "",
                "install_kind": _howto.install_kind(), "self_update": bool(
                    inst.get("available")), "restarts": bool(inst.get("restarts")),
                "install_why": inst.get("why") or "", "how": how,
                "ring": s.ring, "ring_wait_days": s.ring_wait_days, "manage": True,
                "token": None, "tls": "", "fingerprint": "", "plain_http": False}

    def _peer_extras(self, r: dict[str, Any]) -> dict[str, Any]:
        u = r.get("updates") or {}
        how = u.get("how")
        return {"kind": "peer", "status": "ok" if r["online"] else "unreachable",
                "detail": "" if r["online"] else "it does not answer the cluster's request",
                "install_kind": (how or {}).get("kind") or "",
                "self_update": bool(u.get("restarts")) and how is None,
                "restarts": bool(u.get("restarts")), "install_why": "", "how": how,
                "ring": u.get("ring", ""), "ring_wait_days": u.get("ring_wait_days", -1),
                "manage": PEER_CAP in (r.get("caps") or ()) and bool(u.get("peer_manage")),
                "seen_at": self._peer_seen.get(r["id"]), "token": None, "tls": "",
                "fingerprint": "", "plain_http": False, "may_install": True}

    def _remote_extras(self, node: Any, seen: dict[str, Any]) -> dict[str, Any]:
        u = summary_of(seen.get("updates"), can_install=self.can_install(node, seen)) \
            if seen.get("updates") is not None else {}
        inst = _obj(_obj(seen.get("updates")).get("install"))
        how = u.get("how")
        return {"kind": "remote", "status": seen.get("status", "unreachable"),
                "detail": seen.get("detail", ""),
                "install_kind": (how or {}).get("kind") or _text(inst.get("kind"), 40),
                "self_update": inst.get("available") is True,
                "restarts": inst.get("restarts") is True,
                "install_why": _text(inst.get("why")), "how": how,
                "ring": u.get("ring", ""), "ring_wait_days": u.get("ring_wait_days", -1),
                "manage": self.can_install(node, seen), "seen_at": seen.get("ok_at"),
                "token": seen.get("token"), "tls": seen.get("tls", ""),
                "fingerprint": seen.get("fingerprint", ""), "pinned": node.tls_sha256,
                "plain_http": not node.https, "url": node.url}

    def _can(self, row: dict[str, Any]) -> dict[str, str]:
        """What each action does with the node: "" it can be done, else why not (a code
        the page says in its language: off, offline, no-manage, not-auto, nothing,
        by-hand, current, monitor-only)."""
        u = row.get("updates") or {}
        online = row.get("online") and row.get("status", "ok") == "ok"
        if not online:
            return {a: "offline" for a in ACTIONS if a != "refresh"} | {"refresh": ""}
        mode = u.get("mode", "off")
        out = {"refresh": ""}
        if row.get("kind") == "remote" and not row.get("may_install"):
            return out | {"check": "monitor-only", "approve": "monitor-only",
                          "install": "monitor-only"}
        manage = "" if row.get("manage") else ("no-token" if row.get("kind") == "remote"
                                               else "no-manage")
        off = "off" if mode in ("", "off") or u.get("state") == "off" else ""
        out["check"] = off or manage
        out["approve"] = off or manage or ("" if u.get("approval") else (
            "not-auto" if mode != "auto" else "nothing"))
        found = row.get("offered", "") if row.get("kind") == "self" else offers(u)
        if off or not found:
            out["install"] = off or "nothing"
        elif row.get("kind") == "peer":   # (its install request: an installer that restarts)
            out["install"] = "" if u.get("peer_install") else (
                "by-hand" if not u.get("restarts") else "no-manage")
        else:
            out["install"] = manage or ("" if row.get("self_update") else "by-hand")
        return out

    # ------------------------------------------------------------------ actions
    def status(self) -> dict[str, Any]:
        """The last action and each node's result (a copy), or {"state": "none"}."""
        if self._action is None:
            return {"state": "none"}
        return copy.deepcopy(self._action)

    def running(self) -> bool:
        return self._starting or (
            self._action is not None and self._action.get("state") == "running")

    async def act(self, action: str, keys: list[str], *, version: str = "",
                  force: bool = False, by: str, ip: str) -> dict[str, Any]:
        """Do `action` (ACTIONS) on the nodes `keys` (the page's keys). `version`: install
        or approve this release where a node offers it (else each node's own). Returns the
        status at once; the results come in as each node answers. Raises FleetRefused
        ("invalid", "busy", "not-found")."""
        if action not in ACTIONS:
            raise FleetRefused("invalid", f"{action[:40]!r} is not one of {', '.join(ACTIONS)}")
        if version and parse(version) is None:
            raise FleetRefused("invalid", f"{version[:40]!r} is not a release (X.Y.Z)")
        chosen = list(dict.fromkeys(k for k in keys if isinstance(k, str) and k))
        if not chosen:
            raise FleetRefused("invalid", "choose one or more nodes")
        if self.running():
            raise FleetRefused("busy", "an action on the fleet is under way: wait for its end")
        self._starting = True   # (the survey takes a while: no other action begins meanwhile)
        try:
            return await self._start(action, chosen, version, force, by, ip)
        finally:
            self._starting = False

    async def _start(self, action: str, chosen: list[str], version: str, force: bool,
                     by: str, ip: str) -> dict[str, Any]:
        """act()'s action on the nodes `chosen`, once nothing else is under way."""
        rows = {r["key"]: r for r in await self.survey(fresh=False) if r["key"]}
        unknown = [k for k in chosen if k not in rows]
        if unknown:
            raise FleetRefused("not-found", "not a node of this page: " + ", ".join(
                k[:64] for k in unknown[:5]))
        now = self.clock()
        plan = [dict(rows[k]) for k in chosen]
        # a remote node that is this node or a cluster node the action takes too (the same
        # node id): asked once, as that one; one that is this node alone is this node (last)
        ids = {r["id"]: r for r in plan if not r.get("remote") and r.get("id")}
        for r in plan:
            same = ids.get(r.get("instance") or "") if r.get("remote") else None
            if same is not None:
                r["twice"] = same["name"]
        plan.sort(key=_this_node)   # (this node last: an install restarts it)
        self._action = d = {"id": secrets.token_hex(8), "action": action, "version": version,
                            "force": bool(force), "by": _text(by, 100), "started_at": now,
                            "ended_at": None, "state": "running",
                            "nodes": [{"key": r["key"], "name": _text(r["name"], 64),
                                       "addr": r["addr"], "state": "waiting", "detail": ""}
                                      for r in plan]}
        self._task = asyncio.ensure_future(self._run(
            d, action, plan, version, force, by, ip))
        self._task.add_done_callback(self._said_if_failed)
        if action != "refresh":
            self.state.log(f"fleet: {by} asks {len(plan)} node(s) to {action}"
                           + (f" {version}" if version else ""))
        return self.status()

    def _said_if_failed(self, task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is None:
            return
        e = task.exception()
        self.state.log(f"WARNING: fleet: the action stopped: {type(e).__name__}: {e}")
        if self._action is not None:
            self._action["state"] = "done"
            self._action["ended_at"] = self.clock()

    async def wait(self) -> None:
        """Until the action under way has ended (tests, shutdown)."""
        task = self._task
        if task is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(task)

    async def stop_task(self) -> None:
        for task in (self._task, self._scan_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        for name in ("_pool", "_history_pool"):
            pool = getattr(self, name)
            setattr(self, name, None)
            if pool is not None:   # (a request under way ends by its deadline)
                pool.shutdown(wait=False, cancel_futures=True)

    async def _run(self, d: dict[str, Any], action: str, plan: list[dict[str, Any]],
                   version: str, force: bool, by: str, ip: str) -> None:
        """The action `d` (status()'s) on the rows `plan`."""
        entries = {n["key"]: n for n in d["nodes"]}
        others = [r for r in plan if not _this_node(r)]
        mine = [r for r in plan if _this_node(r)]

        async def one(row: dict[str, Any]) -> None:
            entry = entries[row["key"]]
            entry["state"] = "running"
            try:
                state, detail = await self._one(action, row, version, force, by, ip, d["id"])
            except Exception as e:  # (one node's bug must not end the others' results)
                state, detail = "failed", f"{type(e).__name__}: {e}"
            entry["state"], entry["detail"] = state, _text(detail)
            if action != "refresh":
                self.state.log(f"fleet: {action} on {row['name']} ({row['addr']}): {state}"
                               + (f": {entry['detail']}" if entry["detail"] else ""))

        await asyncio.gather(*[one(r) for r in others])
        for r in mine:
            await one(r)
        d["state"], d["ended_at"] = "done", self.clock()
        if action != "refresh":
            audit = getattr(self.state, "audit", None)
            if audit is not None:
                head = ", ".join(filter(None, [
                    version, "forced" if force and action == "install" else ""]))
                head += ": " if head else ""
                audit(ip, f"fleet_{action}", head + names_in(
                    [f"{n['name']}: {n['state']}" + (
                        f" ({n['detail'][:80]})" if n["state"] != "ok" and n["detail"] else "")
                     for n in d["nodes"]], AUDIT_MAX - len(head)), user=by)

    async def _one(self, action: str, row: dict[str, Any], version: str, force: bool,
                   by: str, ip: str, action_id: str) -> tuple[str, str]:
        """One node's part of an action: (result state, detail in English)."""
        kind = row.get("kind")
        if row.get("twice"):
            return "skipped", f"the same node as {row['twice']}, which this action takes too"
        if action == "refresh":
            return await self._refresh(row)
        why = (row.get("can") or {}).get(action, "")
        own_offer = row.get("offered") if row["self"] else offers(row.get("updates") or {})
        target = version or own_offer or ""
        if action in ("install", "approve") and version and own_offer and own_offer != version:
            return "skipped", f"its update check offers {own_offer}, not {version}"
        if action in ("install", "approve") and version and not own_offer:
            return "skipped", f"its update check does not offer {version}"
        if why:
            return "skipped", WHY_TEXT.get(why, why) + (self._how_text(row)
                                                         if why == "by-hand" else "")
        if kind == "self":
            return await self._self(action, target, force, by, ip)
        if kind == "peer":
            return await self._peer(action, row, target, force, by, action_id)
        return await self._remote(action, row, target, force)

    def _how_text(self, row: dict[str, Any]) -> str:
        commands = (row.get("how") or {}).get("commands") or []
        return (": " + " && ".join(commands)) if commands else ""

    async def _refresh(self, row: dict[str, Any]) -> tuple[str, str]:
        if row["self"]:
            await self.state.updates.refresh(force=True)
            return "ok", ""
        if row.get("kind") == "remote":
            node = self.node(row["remote"])
            if node is None:
                return "skipped", "removed meanwhile"
            seen = await self.look(node, fresh=True)
            return ("ok", "") if seen["status"] == "ok" else ("failed", seen["detail"]
                                                              or seen["status"])
        cluster = self.state.cluster
        target = next((t for t in cluster.all_targets()
                       if peer_addr(t["ip"], t["port"]) == row["addr"]), None)
        if target is None:
            return "failed", "no longer a node of the cluster"
        cluster.forget(target)
        data = await cluster.fetch_peer(target)
        return ("ok", "") if isinstance(data, dict) else ("failed", "it does not answer")

    async def _self(self, action: str, version: str, force: bool, by: str,
                    ip: str) -> tuple[str, str]:
        updates = self.state.updates
        try:
            if action == "check":
                out, asked = await updates.check_now()
                if asked:
                    self.state.audit(ip, "update_check", out.get("state", ""), user=by)
                latest = (out.get("latest") or {}).get("version") if isinstance(
                    out.get("latest"), dict) else ""
                return "ok", (f"found {latest}" if latest and out.get("state") in (
                    "available", "unverified") else str(out.get("state", ""))) + (
                    "" if asked else " (checked less than a minute ago)")
            if action == "approve":
                await updates.approve(version, by=by, ip=ip)
                return "ok", f"{version} approved for the maintenance window"
            await updates.install(version, by=f"{by} (fleet updates)", force=force, ip=ip)
            return "ok", f"installing {version}: this node restarts"
        except InstallRefused as e:
            return "failed", f"{e.code}: {e}"
        except RuntimeError as e:   # (check_now while the mode is off)
            return "failed", str(e)

    async def _peer(self, action: str, row: dict[str, Any], version: str, force: bool,
                    by: str, action_id: str) -> tuple[str, str]:
        cluster = self.state.cluster
        target = next((t for t in cluster.all_targets()
                       if peer_addr(t["ip"], t["port"]) == row["addr"]), None)
        if target is None:
            return "failed", "no longer a node of the cluster"
        if action == "check":
            path, fields = CHECK_PATH, {}
        elif action == "approve":
            path, fields = APPROVE_PATH, {"version": version, "approve": "1"}
        else:
            path, fields = PEER_PATH, {"version": version, "rollout": action_id,
                                       "force": "1" if force else "0"}
        answer = await cluster.post_peer(target, path, fields, actor=by, signed=True)
        cluster.forget(target)
        if not isinstance(answer, dict):
            return "failed", "it did not answer (signed)"
        if answer.get("ok") is True:
            if action == "check":
                latest = _text(answer.get("latest"), 40)
                return "ok", (f"found {latest}" if latest else _text(answer.get("state"), 40)) \
                    + ("" if answer.get("checked") else " (checked less than a minute ago)")
            if action == "approve":
                return "ok", f"{version} approved for its maintenance window"
            return "ok", f"installing {version}"
        code = _text(answer.get("error"), 40) or "refused"
        detail = _text(answer.get("detail"))
        return "failed", f"{code}: {detail}" if detail else code

    async def _remote(self, action: str, row: dict[str, Any], version: str,
                      force: bool) -> tuple[str, str]:
        node = self.node(row["remote"])
        if node is None:
            return "skipped", "removed meanwhile"
        try:
            if action == "check":
                r = await self._call(node, "POST", "/api/v1/updates", {},
                                     wait=fleetnet.CHECK_S)
            elif action == "approve":
                r = await self._call(node, "POST", "/api/v1/updates/approve",
                                     {"version": version})
            else:
                r = await self._call(node, "POST", "/api/v1/updates/install",
                                     {"version": version, "force": force},
                                     wait=fleetnet.DEADLINE_S)
        except NodeError as e:
            return "failed", f"{e.code}: {e}"
        self._seen.pop(node.id, None)   # (the page asks it again)
        data = r.data if isinstance(r.data, dict) else {}
        if r.status in (200, 202):
            if action == "check":
                found = _text(_obj(data.get("latest")).get("version"), 40) if data.get("state") in (
                    "available", "unverified") else ""
                return "ok", (f"found {found}" if found else _text(data.get("state"), 40)) + (
                    "" if data.get("checked") is not False else
                    " (checked less than a minute ago)")
            if action == "approve":
                return "ok", f"{version} approved for its maintenance window"
            return "ok", f"installing {version}"
        error = _text(data.get("error"), 40) or f"HTTP {r.status}"
        detail = _text(data.get("detail"))
        return "failed", f"{error}: {detail}" if detail else error

    # ------------------------------------------------------------------ adding nodes
    async def probe(self, url: str, *, plain_http_trusted: bool) -> dict[str, Any]:
        """What an address answers before it is added: {"url" (as it is kept), "https",
        "fingerprint", "ca_valid", "health"}. Nothing but GET /api/v1/health is asked (no
        token). Raises FleetRefused ("invalid", "plain-http", "unreachable",
        "not-ser2netweb")."""
        from ..config import fleet_url, fleet_url_problem

        with i18n.english():
            problem = fleet_url_problem(url)
        if problem:
            raise FleetRefused("invalid", problem)
        url = _askable(fleet_url(url))
        https = url.startswith("https://")
        if not https and not plain_http_trusted:
            raise FleetRefused("plain-http", "an http:// address needs \"I trust this "
                               "network\": the token crosses the network in clear")
        fingerprint, ca = "", False
        try:
            if https:
                fingerprint, ca = await self.offload(fleetnet.certificate, url)
            r = await self.offload(fleetnet.call, url, "GET", fleetnet.HEALTH_PATH,
                                   pin=fingerprint, plain_ok=not https)
        except NodeError as e:
            raise FleetRefused("unreachable", str(e)) from None
        if r.status != 200 or not fleetnet.looks_like_health(r.data):
            raise FleetRefused("not-ser2netweb", f"{url} does not answer as ser2netweb does "
                               f"(GET {fleetnet.HEALTH_PATH}: {r.status})",
                               fingerprint=fingerprint, ca_valid=ca)
        return {"url": url, "https": https, "fingerprint": fingerprint, "ca_valid": ca,
                "health": r.data}

    async def enroll(self, *, url: str, tls_sha256: str, plain_http_trusted: bool,
                     user: str, password: str, totp: str, scope: str = "", label: str,
                     scopes: Optional[list[str]] = None) -> str:
        """Have the node make a token for this page (POST /api/v1/fleet/enroll there, 3.5.0
        and later) with its admin's user name, password (and two-factor code): the token
        (enroll_scopes: also the scopes it got). Raises FleetRefused as enroll_scopes."""
        token, _got = await self.enroll_scopes(
            url=url, tls_sha256=tls_sha256, plain_http_trusted=plain_http_trusted, user=user,
            password=password, totp=totp, scopes=scopes or [scope], label=label)
        return token

    async def enroll_scopes(self, *, url: str, tls_sha256: str, plain_http_trusted: bool,
                            user: str, password: str, totp: str, scopes: list[str],
                            label: str) -> tuple[str, list[str]]:
        """enroll(): (the token, the scopes it has there). One scope goes as "scope" (what
        3.5.0 takes), several as "scopes" (3.6.0); a node before 3.6.0 refuses those, and
        is then asked once more for the fleet scope among them alone - the token works
        without the others (History: read needs 3.6.0 there). The credentials go to that
        node once (twice for such an older node), over the connection its confirmed
        certificate protects, and are kept nowhere: only to an https:// address, never
        over plain HTTP (a token is pasted there). Raises FleetRefused ("https-only",
        "unreachable", "tls-mismatch", "credentials", "too-many", "forbidden", "old",
        "old-scopes": a node before 3.6.0 asked for a scope it does not have, "invalid")."""
        from ..config import FLEET_SCOPES, normalize_scopes

        if not url.lower().startswith("https://"):
            raise FleetRefused("https-only", "a user name and password are sent only over "
                               "https://: over plain HTTP, paste a token made on the node")
        wanted = list(normalize_scopes(scopes))
        if not wanted:
            raise FleetRefused("invalid", "no scope for the token")
        body: dict[str, Any] = {"user": user, "password": password, "label": label,
                                **({"totp": totp} if totp else {})}
        try:
            r = await self._enroll_call(url, tls_sha256, plain_http_trusted, {
                **body, **({"scope": wanted[0]} if len(wanted) == 1 else {"scopes": wanted})})
            data = r.data if isinstance(r.data, dict) else {}
            # a node before 3.6.0: "scope" alone, of its fleet scopes (its answer does not
            # name "scopes", as 3.6.0's does)
            older = r.status == 400 and "scopes" not in str(data.get("detail") or "")
            fleet = [s for s in wanted if s in FLEET_SCOPES]
            if older and len(wanted) > 1 and fleet:
                r = await self._enroll_call(url, tls_sha256, plain_http_trusted,
                                            {**body, "scope": fleet[0]})
                wanted = fleet[:1]
            elif older and not fleet:
                raise FleetRefused("old-scopes", "the node runs a release before 3.6.0, "
                                   "which makes tokens with a fleet scope only: History: read "
                                   "needs 3.6.0 there")
        finally:
            body.clear()
        data = r.data if isinstance(r.data, dict) else {}
        if r.status == 201 and isinstance(data.get("token"), str):
            got = data.get("scopes")
            return str(data["token"]), [s for s in got if isinstance(s, str)] \
                if isinstance(got, list) else wanted
        detail = _text(data.get("detail")) or f"HTTP {r.status}"
        if r.status == 404:
            raise FleetRefused("old", "the node runs a version before 3.5.0, which can't make "
                               "a token this way: make one in its Settings -> API tokens and "
                               "paste it")
        if r.status == 401:
            raise FleetRefused("credentials", detail)
        if r.status == 429:
            raise FleetRefused("too-many", detail)
        if r.status == 403:
            raise FleetRefused("forbidden", detail)
        raise FleetRefused("invalid", detail)

    async def _enroll_call(self, url: str, pin: str, plain: bool,
                           body: dict[str, Any]) -> fleetnet.Reply:
        """One POST /api/v1/fleet/enroll (enroll_scopes); its body is cleared after."""
        try:
            return await self.offload(fleetnet.call, url, "POST", "/api/v1/fleet/enroll",
                                      pin=pin, plain_ok=plain, body=body)
        except NodeError as e:
            if e.code in ("tls-changed", "tls-unconfirmed"):
                raise FleetRefused("tls-mismatch", str(e), fingerprint=e.fingerprint) from None
            raise FleetRefused("unreachable", str(e)) from None
        finally:
            body.clear()

    async def add(self, *, name: str, url: str, token: str, may_install: bool,
                  plain_http_trusted: bool, tls_sha256: str, by: str, ip: str) -> Any:
        """Add a remote node: its address answers as ser2netweb, its certificate is the
        one confirmed (`tls_sha256`; one a CA this system trusts issued for the name needs
        none) and its GET /api/v1/info takes the token. Saved in config.json; the audit
        log says who added what (fleet_node_add). Returns the node. Raises FleetRefused."""
        from ..config import (FLEET_NAME_MAX, FLEET_NODES_MAX, ConfigError, FleetNode,
                              fleet_url, fleet_url_problem, new_api_token_id, tls_fingerprint)

        with i18n.english():
            problem = fleet_url_problem(url)
        if problem:
            raise FleetRefused("invalid", problem)
        url = _askable(fleet_url(url))
        name = " ".join(str(name or "").split())[:FLEET_NAME_MAX]
        token = str(token or "").strip()
        if problem := token_problem(token):
            raise FleetRefused("invalid", problem)
        if any(n.url == url for n in self.nodes):
            raise FleetRefused("exists", f"{url} is a remote node already")
        if len(self.nodes) >= FLEET_NODES_MAX:
            raise FleetRefused("full", f"there are {FLEET_NODES_MAX} remote nodes already")
        pin = tls_fingerprint(tls_sha256)
        if tls_sha256 and not pin:
            raise FleetRefused("invalid", "the certificate fingerprint is 64 hex digits")
        https = url.startswith("https://")
        if not https and not plain_http_trusted:
            raise FleetRefused("plain-http", "an http:// address needs \"I trust this "
                               "network\": the token crosses the network in clear")
        if https:
            try:
                seen, ca = await self.offload(fleetnet.certificate, url)
            except NodeError as e:
                raise FleetRefused("unreachable", str(e)) from None
            if pin and seen != pin:
                raise FleetRefused("tls-mismatch", "the node presents another certificate "
                                   "than the one confirmed", fingerprint=seen, ca_valid=ca)
            if not pin and not ca:
                raise FleetRefused("tls-unconfirmed", "confirm the node's certificate "
                                   "fingerprint first", fingerprint=seen, ca_valid=ca)
            pin = seen
        node = FleetNode(id=new_api_token_id(), name=name, url=url, token=token,
                         tls_sha256=pin if https else "",
                         plain_http_trusted=bool(plain_http_trusted) and not https,
                         may_install=bool(may_install))
        seen_now = await self._look(node)
        if seen_now["status"] != "ok":
            self._seen.pop(node.id, None)
            code = seen_now["status"] if seen_now["status"] in (
                "token-refused", "not-ser2netweb", "unreachable", "tls-changed") else "unreachable"
            raise FleetRefused("tls-mismatch" if code == "tls-changed" else code,
                               seen_now["detail"] or code, fingerprint=seen_now["fingerprint"])
        info = seen_now.get("info") or {}
        if not node.name:
            node.name = info.get("name") or addr_of(url)
        try:
            async with self.state.edit_config():
                if any(n.url == url for n in self.state.config.fleet.nodes):
                    raise ConfigError(f"{url} is a remote node already")
                self.state.config.fleet.nodes.append(node)
        except ConfigError as e:
            self._seen.pop(node.id, None)
            raise _not_saved(e) from None
        power = seen_now.get("token") or {}
        self.state.log(f"fleet: {by} added the remote node {node.name} ({url}, "
                       f"{'may install' if node.may_install else 'monitor only'}"
                       + (", plain HTTP on a trusted network" if not https else "") + ")")
        self.state.audit(ip, "fleet_node_add",
                         f"{node.name} {url} ({'may install' if node.may_install else 'monitor only'}; "
                         f"token: {','.join(power.get('scopes') or []) or power.get('scope') or power.get('role', '?')}"
                         + ("; plain HTTP" if not https else f"; certificate {pin[:16]}…")
                         + ")", user=by)
        return node

    async def remove(self, node_id: str, *, by: str, ip: str) -> Any:
        """Remove a remote node (and its token). Raises FleetRefused ("not-found",
        "save-failed")."""
        from ..config import ConfigError

        gone = None
        try:
            async with self.state.edit_config():
                gone = self.state.config.fleet.get(node_id)
                if gone is None:
                    raise ConfigError("no such remote node (it may have been removed already)")
                self.state.config.fleet.nodes.remove(gone)
        except ConfigError as e:
            raise _not_saved(e, missing=gone is None) from None
        self._seen.pop(node_id, None)
        self._asked.pop(node_id, None)
        self.state.log(f"fleet: {by} removed the remote node {gone.name} ({gone.url})")
        self.state.audit(ip, "fleet_node_remove", f"{gone.name} {gone.url}", user=by)
        return gone

    async def confirm(self, node_id: str, fingerprint: str, *, by: str, ip: str) -> Any:
        """An admin confirms the certificate a remote node presents now (`fingerprint`,
        as the page showed it): it is pinned. Raises FleetRefused ("not-found",
        "invalid", "unreachable", "save-failed", "tls-mismatch": it presents another one
        now)."""
        from ..config import ConfigError, tls_fingerprint

        node = self.node(node_id)
        if node is None:
            raise FleetRefused("not-found", "no such remote node")
        pin = tls_fingerprint(fingerprint)
        if not node.https or not pin:
            raise FleetRefused("invalid", "a fingerprint of 64 hex digits, for an https:// node")
        try:
            seen, _ca = await self.offload(fleetnet.certificate, node.url)
        except NodeError as e:
            raise FleetRefused("unreachable", str(e)) from None
        if seen != pin:
            raise FleetRefused("tls-mismatch", "the node presents another certificate now",
                               fingerprint=seen)
        old, current = node.tls_sha256, None
        try:
            async with self.state.edit_config():
                current = self.state.config.fleet.get(node_id)
                if current is None:
                    raise ConfigError("no such remote node")
                current.tls_sha256 = pin
        except ConfigError as e:
            raise _not_saved(e, missing=current is None) from None
        self._seen.pop(node_id, None)
        self.state.log(f"fleet: {by} confirmed the certificate of {node.name} ({node.url}): "
                       f"{pin}" + (f" (was {old})" if old else ""))
        self.state.audit(ip, "fleet_node_certificate", f"{node.name} {node.url}: {pin[:16]}…"
                         + (f" (was {old[:16]}…)" if old else ""), user=by)
        return node

    def known_urls(self) -> set[str]:
        return {n.url for n in self.nodes}

    # ------------------------------------------------------------------ the scan
    def scan_status(self) -> dict[str, Any]:
        if self._scan is None:
            return {"state": "none"}
        out = copy.deepcopy(self._scan)
        known = self.known_urls()
        for f in out.get("found") or []:
            f["known"] = f["url"] in known
        return out

    async def scan_start(self, cidr: str, ports: list[int], *, by: str,
                         ip: str) -> dict[str, Any]:
        """Start a scan (the module docstring). Raises FleetRefused ("scan": the range or
        the ports; "busy": one runs)."""
        if self._scan is not None and self._scan.get("state") == "running":
            raise FleetRefused("busy", "a scan is under way")
        try:
            targets = fleetnet.scan_targets(cidr, ports)
        except fleetnet.ScanRefused as e:
            raise FleetRefused("scan", str(e)) from None
        shown = ", ".join(str(p) for p in dict.fromkeys(ports))
        self._scan = {"id": secrets.token_hex(8), "cidr": cidr.strip(), "ports": list(
            dict.fromkeys(ports)), "by": _text(by, 100), "started_at": self.clock(),
            "ended_at": None, "state": "running", "done": 0, "total": len(targets),
            "found": []}
        self.state.log(f"fleet: {by} scans {cidr.strip()} (ports {shown}) for ser2netweb nodes")
        self.state.audit(ip, "fleet_scan", f"{cidr.strip()} ports {shown} "
                         f"({len(targets)} probes)", user=by)
        self._scan_task = asyncio.ensure_future(self._scanning(targets))
        return self.scan_status()

    async def _scanning(self, targets: list[tuple[str, int]]) -> None:
        scan = self._scan
        if scan is None:
            return

        def progress(done: int, _total: int) -> None:
            scan["done"] = done
        try:
            found = await fleetnet.scan(targets, progress=progress)
        except Exception as e:  # (a bug must not leave it "running")
            self.state.log(f"WARNING: fleet: the scan stopped: {type(e).__name__}: {e}")
            found = []
        own = {self._own_url()}
        scan["found"] = [{**f, "self": f["url"] in own} for f in found]
        scan["state"], scan["ended_at"] = "done", self.clock()
        self.state.log(f"fleet: the scan of {scan['cidr']} found {len(found)} ser2netweb "
                       "node(s)" + (": " + ", ".join(f["url"] for f in found[:20])
                                    if found else ""))

    def _own_url(self) -> str:
        ip, port, scheme = self.state.cluster.advertised()
        host = f"[{ip}]" if ":" in str(ip) else str(ip)
        return f"{scheme}://{host}:{port}"


def _this_node(row: dict[str, Any]) -> bool:
    """Is the row this node: its own, or a remote node with this node's id."""
    return bool(row.get("self") or row.get("same_self"))


# why an action does not take a node (_can's codes), in English (results, REST); the page
# says them in its language (web/routes/fleet.py)
WHY_TEXT = {
    "offline": "it does not answer",
    "monitor-only": "added monitor only",
    "no-token": "its token may not check, approve or install updates",
    "no-manage": "it does not take update requests from other nodes "
                 "(updates.allow_peer_install is off there, or it runs a version before 3.5.0)",
    "off": "its updates are off",
    "not-auto": "approvals are for the mode Automatic",
    "nothing": "its update check offers no release that needs this",
    "by-hand": "it does not install an update by itself: run its command",
    "current": "it runs this version or a newer one",
}