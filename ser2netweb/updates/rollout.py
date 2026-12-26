"""A fleet rollout: an admin of this node has a release installed on several nodes of the
LAN cluster (the cluster panel's "Update nodes…", POST /api/v1/updates/rollout), one node
first (the canary), then the others a few at a time, this node last (AppState.rollout).

A node can be in a rollout of version X when it is online, its link to this node is signed
(protocol v2: never the raw key of a node running 2.8.0 or older), its /api/cluster/local
has the cap "rollout" and "updates": {"peer_install": true} (its own admin allowed peers'
install requests: updates.allow_peer_install), its updates are not off, its installer
restarts ser2netweb by itself, and it runs a version older than X. This node itself: the
same without allow_peer_install (its admin starts the rollout), and its own update check
must offer X. eligible() says why each node can't.

The run (the task "update-rollout"):
  1. the canary is asked and waited for; when it is skipped, the next node is the canary
     (one node at a time until one runs the version);
  2. then the other nodes in the panel's order, `batch` (1..BATCH_MAX) at a time;
  3. this node last: its entry "installing", then UpdateChecker.install(X) as an admin's
     Install would (the installer restarts ser2netweb; the rollout goes on at the start).
Asking a node is a signed POST of /api/cluster/update/install {version, rollout, force}
(ClusterDiscovery.post_peer(..., signed=True)): that node installs only what its own
check offers and verified itself (UpdateChecker.peer_install). Its answer:
  {"ok": true, "at": <its clock>}        asked
  {"ok": false, "error": "busy", ...}    asked again every BUSY_RETRY_S, for BUSY_MAX_S,
                                         then skipped
  any other refusal                      skipped, with its detail (not-allowed,
                                         approval-needed, not-found, not-installable, off)
  no (signed) answer                     it may have taken the request all the same (the
                                         answer was lost or late): looked at every POLL_S
                                         (while it downloads: for BUSY_MAX_S) and asked
                                         again, ASK_AGAIN times, then skipped:
                                         offline (at once when it did not answer before the
                                         request either)
A skip is not a failure. An asked node is looked at every POLL_S (its /api/cluster/local,
asked again: ClusterDiscovery.forget()): installed when it runs X and its last
installation ("updates": {"last": ...}) is X, installed, at or after the time it answered
the request; failed / rolled back when that says so, or when its installation failed
before the hand-over ("install": "failed"); offline in between is the restart. Nothing
decided within NODE_TIMEOUT_S: failed, "no answer". A rollout ends
  done     every node installed or skipped,
  failed   a node failed, was rolled back or did not answer: no other node is asked, the
           rest are skipped ("not asked after N failed"); the update_failed notification,
  stopped  an admin stopped it: the nodes already asked are waited for, no other is asked.

rollout.json (<data>/updates/, written whole like the other update files; only the
coordinator's; the last rollout is kept, and shown, until the next one starts) lets the
run go on after a restart of this node (its own update, or any): resume() at the start
waits again for the nodes that were asked (their timeout counts from their "at"), decides
this node's own "installing" entry by UpdateChecker.last(), and goes on or ends.

Audit (this node): update_rollout_start (the version, the nodes, the batch, force),
update_rollout_stop, update_rollout_end (how it ended, the counts); all.log: a line per
node change. Standard library only.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from .. import __version__, asyncwait
from ..engine.cluster import peer_addr
from . import install as _install
from .service import InstallRefused
from .version import newer, parse

ROLLOUT_STATES = ("running", "stopping", "done", "stopped", "failed")
NODE_STATES = ("waiting", "asked", "installing", "installed", "failed", "rolled-back",
               "skipped")
ACTIVE = ("running", "stopping")              # a rollout under way
POLL_S = 10.0              # an asked node's /api/cluster/local is looked at this often
NODE_TIMEOUT_S = 1200.0    # a node that decided nothing for this long has failed
BUSY_RETRY_S = 60.0        # a node that answered "busy" is asked again this soon ...
BUSY_MAX_S = 1800.0        # ... for this long, then skipped
ASK_AGAIN = 2              # a node whose answer did not come is asked again this often
BATCH_MAX = 5              # nodes asked at a time after the canary
NODES_MAX = 100            # nodes in one rollout (rollout.json stays below its size limit)
PEER_PATH = "/api/cluster/update/install"
CAP = "rollout"            # the cap of a node that has PEER_PATH
FORMAT = 1
_ID = re.compile(r"[0-9a-f]{16}")
AUDIT_MAX = 500            # an audit record's detail, at most (state.AUDIT_FIELD_MAX)
_TEXT_MAX = 200            # a name, an address or a detail in rollout.json, at most
# a node's install states while an update is under way there
_UNDER_WAY = ("downloading", "installing", "waiting-restart")

# why a node can't be in a rollout of a version: code -> the English text (REST, logs);
# the panel says it in its language (web/routes/cluster.py)
WHY_NOT = {
    "offline": "offline or unreachable",
    "unsigned": "its link to this node is not signed (a node running 2.8.0 or older, or one "
                "that does not take this node's cluster key)",
    "old": "it runs a version before 3.3.0, which can't be updated from another node",
    "off": "its updates are off (updates.mode)",
    "no-restart": "its installation does not install an update and restart by itself",
    "current": "it runs this version or a newer one",
    "not-allowed": "it does not take install requests from other nodes "
                   "(updates.allow_peer_install is off there)",
    "not-offered": "this node's update check does not offer this version",
    "not-installable": "this installation can't install the update by itself now",
    "monitor-only": "it was added monitor only, or its token may not install updates",
    "twice": "it is another row's node (the same node id): choose it once",
}
# the id of a remote node of the Fleet updates page in a rollout (and on that page):
# this prefix and its id in config.json's fleet section (updates/fleet.py)
REMOTE = "fleet:"


class RolloutRefused(Exception):
    """Why a rollout was not started (the text: English, one line). `code`: "cluster-off"
    (the LAN cluster is off on this node), "busy" (one runs), "not-found" (no node
    offers that version), "not-eligible" (`nodes`: node id -> why it can't)."""

    def __init__(self, code: str, text: str, nodes: Optional[dict[str, str]] = None) -> None:
        super().__init__(text)
        self.code = code
        self.nodes = nodes or {}


def _text(value: Any, limit: int = _TEXT_MAX) -> str:
    """A string of a peer's answer as kept and shown: one line, at most `limit`."""
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def names_in(names: list[str], room: int) -> str:
    """The names for a record with `room` characters left: as many as fit, then how many
    more there are."""
    out = ", ".join(names)
    kept = len(names)
    while kept and len(out) > room:
        kept -= 1
        more = f"and {len(names) - kept} more"
        out = ", ".join([*names[:kept], more])
    return out


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value == value else None


def read_updates(value: object) -> dict[str, Any]:
    """A node's "updates" of /api/cluster/local (UpdateChecker.summary) as this node uses
    it, whatever the node sent: mode, state, latest, kind, install, auto (text); restarts,
    approval, peer_install (true only when the node says so); last ({"id", "to", "state",
    "at"} or None); ring ("early", "main"; "" from a node before 3.5.0). A node before
    3.3.0 sends none: {} then; one before the rollout (3.3.0's first nodes) leaves the
    newer keys out: false, "" and None."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {k: _text(value.get(k), 40) for k in
                           ("mode", "state", "latest", "kind", "install", "auto")}
    out["ring"] = value["ring"] if value.get("ring") in ("early", "main") else ""
    # (3.5.0: the main ring's wait, -1 when the node does not say; peer_manage: a Fleet
    # updates page may check and approve there; how: the commands of an installation
    # that does not update itself)
    wait = value.get("ring_wait_days")
    out["ring_wait_days"] = wait if isinstance(wait, int) and not isinstance(wait, bool) \
        and 0 <= wait <= 60 else -1
    for k in ("restarts", "approval", "peer_install", "peer_manage"):
        out[k] = value.get(k) is True
    how = value.get("how")
    commands = how.get("commands") if isinstance(how, dict) else None
    out["how"] = {"kind": _text(how.get("kind"), 40), "label": _text(how.get("label"), 80),
                  "commands": [_text(c, 300) for c in commands[:8] if isinstance(c, str)]
                  if isinstance(commands, list) else []} if isinstance(how, dict) else None
    last = value.get("last")
    out["last"] = {"id": _text(last.get("id"), 40), "to": _text(last.get("to"), 40),
                   "state": _text(last.get("state"), 40), "at": _number(last.get("at"))} \
        if isinstance(last, dict) else None
    return out


def offers(updates: dict[str, Any]) -> str:
    """The release a node's check found ("" for none, or one it refused)."""
    latest = updates.get("latest") or ""
    v = parse(latest)
    return latest if updates.get("state") in ("available", "unverified") \
        and v is not None and v.is_release else ""


def why_not(node: dict[str, Any], version: str) -> str:
    """Why `node` (a row of Rollout.survey()) can't be in a rollout of `version`: a WHY_NOT
    code, "" when it can."""
    updates = node.get("updates") or {}
    if node.get("self"):
        if updates.get("mode", "off") == "off" or updates.get("state") == "off":
            return "off"
        if not updates.get("restarts"):
            return "no-restart"
        if not newer(version, node.get("version")):
            return "current"
        if not node.get("available"):
            return "not-installable"
        if node.get("offered") != version:
            return "not-offered"
        return ""
    if not node.get("online"):
        return "offline"
    if not node.get("signed"):
        return "unsigned"
    if CAP not in (node.get("caps") or ()):
        return "old"
    if updates.get("mode", "off") == "off" or updates.get("state") == "off":
        return "off"
    if not updates.get("restarts"):
        return "no-restart"
    if not newer(version, node.get("version")):
        return "current"
    if not updates.get("peer_install"):
        # (a remote node: added monitor only, its token can't, or its installer can't now)
        return ("monitor-only" if not (node.get("may_install") and node.get("token_install"))
                else "not-installable") if node.get("remote") else "not-allowed"
    return ""


def candidates(nodes: list[dict[str, Any]]) -> list[str]:
    """The versions a rollout may install, newest first: what this node's check offers and
    what the nodes' checks found."""
    found = {v for v in ((n.get("offered") if n.get("self") else offers(n.get("updates") or {}))
                         for n in nodes) if v}
    out: list[str] = []
    for v in found:
        at = next((i for i, w in enumerate(out) if newer(v, w)), len(out))
        out.insert(at, v)
    return out


def default_version(nodes: list[dict[str, Any]]) -> str:
    """The version the panel offers first: this node's offered release, else the newest one
    the nodes found ("" for none)."""
    own = next((n.get("offered") for n in nodes if n.get("self")), "")
    if own:
        return str(own)
    found = candidates(nodes)
    return found[0] if found else ""


def counts(data: dict[str, Any]) -> dict[str, int]:
    """How many nodes of a rollout are in each state."""
    out = {s: 0 for s in NODE_STATES}
    for n in data.get("nodes") or []:
        if n.get("state") in out:
            out[n["state"]] += 1
    return out


def valid(data: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """rollout.json's content when it makes sense, else None."""
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) \
            or not _ID.fullmatch(data["id"]) or parse(data.get("version")) is None \
            or data.get("state") not in ROLLOUT_STATES \
            or not isinstance(data.get("nodes"), list) or not data["nodes"]:
        return None
    for n in data["nodes"]:
        if not isinstance(n, dict) or not isinstance(n.get("id"), str) \
                or not isinstance(n.get("addr"), str) or n.get("state") not in NODE_STATES \
                or _number(n.get("at")) is None:
            return None
    return data


class Rollout:
    """The rollout this node coordinates (the module docstring). Its coroutines run on the
    event loop; `clock` (epoch seconds), `sleep` and `offload` (file I/O off the loop) are
    what tests replace."""

    def __init__(self, state: Any, clock: Callable[[], float] = time.time) -> None:
        self.state = state
        self.clock = clock
        self.sleep: Callable[[float], Awaitable[None]] = self._nap
        self.offload: Callable[..., Awaitable[Any]] = asyncio.to_thread
        self._data: Optional[dict[str, Any]] = None   # rollout.json as it is now
        self._ip = "local"                             # the admin's address (own install)
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._starting: Optional[asyncio.Lock] = None
        self._saving: Optional[asyncio.Lock] = None
        self._save_failed = False

    # ---- what the others read ----
    @property
    def path(self) -> str:
        return os.path.join(_install.updates_dir(self.state.data_dir), _install.ROLLOUT_FILE)

    def status(self) -> dict[str, Any]:
        """rollout.json as it is now (a copy), or {"state": "none"}."""
        if self._data is None:
            return {"state": "none"}
        out = copy.deepcopy(self._data)
        out.pop("format", None)
        return out

    def running(self) -> bool:
        return self._data is not None and self._data.get("state") in ACTIVE

    def brief(self) -> Optional[dict[str, Any]]:
        """What the cluster panel says of the rollout: its id, version, state and how many
        of its nodes are done, or None."""
        d = self._data
        if d is None:
            return None
        c = counts(d)
        return {"id": d["id"], "version": d["version"], "state": d["state"],
                "total": len(d["nodes"]),
                "done": c["installed"] + c["skipped"] + c["failed"] + c["rolled-back"],
                "failed": c["failed"] + c["rolled-back"]}

    # ---- the nodes ----
    def own(self) -> dict[str, Any]:
        """This node as a rollout sees it (a row of survey())."""
        state = self.state
        cfg = state.config
        updates = state.updates
        summary = read_updates(updates.summary())
        offered = updates.offered()
        latest = ((offered or {}).get("latest") or {}).get("version") \
            if offered is not None and offered.get("state") != "rejected" else ""
        ip, port, _scheme = state.cluster.advertised()
        return {"id": str(cfg.instance_id), "name": _node_label(cfg), "self": True,
                "addr": peer_addr(ip, port), "online": True, "signed": True,
                "version": __version__, "caps": [CAP], "updates": summary,
                "available": bool(updates.install_status(public=False).get("available")),
                "offered": latest or "", "target": None}

    @staticmethod
    def peer(target: dict[str, Any], data: Optional[dict[str, Any]],
             signed: bool) -> dict[str, Any]:
        """A peer as a rollout sees it (a row of survey()): `data` its /api/cluster/local
        answer (None: no answer), `signed` whether its link is signed (v2)."""
        addr = peer_addr(target["ip"], target["port"])
        if not isinstance(data, dict):
            return {"id": _text(target.get("id"), 64), "name": _text(target.get("name")) or addr,
                    "self": False, "addr": addr, "online": False, "signed": signed,
                    "version": "", "caps": [], "updates": {}, "target": target}
        caps = data.get("caps")
        return {"id": _text(data.get("id"), 64) or _text(target.get("id"), 64),
                "name": _text(data.get("name")) or addr, "self": False, "addr": addr,
                "online": True, "signed": signed, "version": _text(data.get("version"), 40),
                "caps": [c for c in caps if isinstance(c, str)] if isinstance(caps, list) else [],
                "updates": read_updates(data.get("updates")), "target": target}

    async def survey(self, fresh: bool = False, remote: bool = False) -> list[dict[str, Any]]:
        """The nodes in the panel's order (this node first), each with what a rollout needs
        to know; `fresh`: the peers asked again now (not their answers of the last few
        seconds); `remote`: the remote nodes of the Fleet updates page too, last (their
        ids REMOTE + their id in config.json: updates/fleet.py)."""
        cluster = self.state.cluster
        nodes = [self.own()]
        fleet = getattr(self.state, "fleet", None)
        if self.state.config.cluster.active:
            targets = cluster.all_targets()
            if fresh:
                for t in targets:
                    cluster.forget(t)
            answers = await asyncio.gather(*[cluster.fetch_peer(t) for t in targets]) \
                if targets else []
            for t, data in zip(targets, answers, strict=True):
                signed = (cluster.peer_state(t) or {}).get("auth") == "v2"
                nodes.append(self.peer(t, data if isinstance(data, dict) else None, signed))
        if remote and fleet is not None:
            nodes += await fleet.rollout_rows(fresh)
        return nodes

    async def eligible(self, version: str) -> dict[str, str]:
        """Node id -> "" when it can be in a rollout of `version`, else why not (English)."""
        nodes = await self.survey(fresh=True)
        return {n["id"]: WHY_NOT.get(c, c) if (c := why_not(n, version)) else ""
                for n in nodes if n["id"]}

    # ---- starting and stopping ----
    async def start(self, version: str, node_ids: list[str], *, canary: Optional[str] = None,
                    batch: int = 1, force: bool = False, by: str, ip: str) -> dict[str, Any]:
        """Start a rollout of `version` to the nodes `node_ids` (ids as the fleet view has
        them; this node's own for itself). `canary`: the node asked first (else the first
        of them that is not this node); `batch`: how many are asked at a time after it;
        `force`: also where something runs that an installation interrupts. Returns the
        status. Raises RolloutRefused."""
        if self._starting is None:
            self._starting = asyncio.Lock()
        async with self._starting:
            far = any(isinstance(i, str) and i.startswith(REMOTE) for i in node_ids)
            if not self.state.config.cluster.active and not far:
                raise RolloutRefused("cluster-off", "the LAN cluster is off on this node")
            if self.running():
                d = self._data or {}
                raise RolloutRefused("busy", f"rollout {d.get('id')} of {d.get('version')} "
                                     "is under way")
            nodes = await self.survey(fresh=True, remote=far)
            if version not in candidates(nodes):
                raise RolloutRefused("not-found", f"{version} is not a release this node or "
                                     "a cluster node's update check found")
            chosen = list(dict.fromkeys(i for i in node_ids if isinstance(i, str)))
            if not chosen:
                raise RolloutRefused("not-eligible", "no node was chosen")
            if len(chosen) > NODES_MAX:
                raise RolloutRefused("not-eligible", f"at most {NODES_MAX} nodes at a time")
            rows = {n["id"]: n for n in nodes if n["id"]}
            bad = {i: (WHY_NOT.get(c, c) if (c := why_not(rows[i], version)) else "")
                   if i in rows else "not a node of this cluster" for i in chosen}
            # a remote node that is this node or a cluster node chosen too: once only
            same = {rows[i].get("instance") or i for i in chosen if i in rows
                    and not rows[i].get("remote")}
            for i in chosen:
                if i in rows and rows[i].get("remote") and not bad.get(i) \
                        and rows[i].get("instance") in same:
                    bad[i] = WHY_NOT["twice"]
            bad = {i: why for i, why in bad.items() if why}
            if bad:
                raise RolloutRefused("not-eligible", "not every node chosen can be updated: "
                                     + "; ".join(f"{i}: {w}" for i, w in bad.items()), bad)
            order = [n for n in nodes if n["id"] in chosen]
            mine = [n for n in order if n["self"]]
            others = [n for n in order if not n["self"]]
            if canary is None or canary == "":
                canary = others[0]["id"] if others else mine[0]["id"]
            elif canary not in chosen:
                raise RolloutRefused("not-eligible", "the canary must be one of the nodes "
                                     "chosen", {canary: "not chosen"})
            elif others and mine and canary == mine[0]["id"]:
                raise RolloutRefused("not-eligible", "this node updates itself last: choose "
                                     "another node as the canary",
                                     {canary: "this node updates itself last"})
            first = [n for n in order if n["id"] == canary]
            plan = first + [n for n in others if n["id"] != canary] \
                + [n for n in mine if n["id"] != canary]
            now = self.clock()
            data: dict[str, Any] = {
                "format": FORMAT, "id": secrets.token_hex(8), "version": version,
                "by": _text(by, 100), "started_at": now, "state": "running", "detail": "",
                "batch": max(1, min(BATCH_MAX, int(batch))), "force": bool(force),
                "ended_at": None,
                "nodes": [{"id": n["id"], "name": _text(n["name"]), "addr": n["addr"],
                           "self": bool(n["self"]), "canary": n["id"] == canary,
                           "state": "waiting", "from": n["version"], "asked_at": None,
                           "detail": "", "at": now,
                           **({"remote": True} if n.get("remote") else {})} for n in plan]}
            self._data, self._ip = data, ip or "local"
            await self._save()
            # (the names last: a record of a long list is cut)
            head = (f"{version} to {len(plan)} node(s); batch {data['batch']}"
                    + (", forced" if force else "") + f" (rollout {data['id']}): ")
            self._audit(ip, "update_rollout_start", head + names_in(
                [f"{n['name']} ({n['addr']})" for n in data["nodes"]],
                AUDIT_MAX - len(head)), by)
            self.state.log(f"updates: rollout {data['id']}: {by} updates {len(plan)} node(s) "
                           f"to ser2netweb {version}, {data['nodes'][0]['name']} first, then "
                           f"{data['batch']} at a time" + (" (forced)" if force else ""))
            self._go()
            return self.status()

    async def stop(self, by: str, ip: str) -> dict[str, Any]:
        """An admin stops the rollout: the nodes asked already are waited for, no other is
        asked. Returns the status (unchanged when none runs)."""
        d = self._data
        if d is None or d["state"] != "running":
            return self.status()
        d["state"], d["detail"] = "stopping", f"stopped by {_text(by, 100)}"
        await self._save()
        self._audit(ip, "update_rollout_stop", f"{d['version']} (rollout {d['id']})", by)
        self.state.log(f"updates: rollout {d['id']}: {by} stops it; the nodes asked already "
                       "are waited for")
        if self._wake is not None:   # (a node that waits to be asked again is told now;
            self._wake.set()         # the waits for the nodes asked go on as they were)
            self._wake.clear()
        if self._task is None or self._task.done():
            self._go()   # (nothing runs it: it ends now)
        return self.status()

    async def resume(self) -> None:
        """At the start: read rollout.json; a rollout under way goes on."""
        data = valid(await self.offload(_install.read_json, self.path))
        self._data = data
        if data is not None and data["state"] in ACTIVE:
            self.state.log(f"updates: rollout {data['id']} of ser2netweb {data['version']} "
                           "goes on after the start")
            self._go()

    async def stop_task(self) -> None:
        """At shutdown: the run ends here (rollout.json says where it was; resume() goes on
        from there)."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # ---- the run ----
    def _go(self) -> None:
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="update-rollout")
        self._task.add_done_callback(self._said_if_failed)

    def _said_if_failed(self, task: asyncio.Task) -> None:
        if task.cancelled() or task.exception() is None:
            return
        e = task.exception()
        self.state.log(f"WARNING: updates: the rollout stopped: {type(e).__name__}: {e}")

    async def _nap(self, seconds: float) -> None:
        """asyncio.sleep that a stop() ends early."""
        wake = self._wake
        if wake is None:
            await asyncio.sleep(seconds)
            return
        # (stop_task() cancels the run here: asyncwait, whose cancellation is never lost)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncwait.wait_for(wake.wait(), seconds)

    def _stopping(self) -> bool:
        return self._data is not None and self._data["state"] == "stopping"

    def _failed(self) -> Optional[dict[str, Any]]:
        d = self._data or {}
        return next((n for n in d.get("nodes") or [] if n["state"] in ("failed", "rolled-back")),
                    None)

    async def _run(self) -> None:
        d = self._data
        if d is None:
            return
        try:
            flying = [n for n in d["nodes"] if n["state"] in ("asked", "installing")]
            if flying:   # (asked before a restart of this node)
                await asyncio.gather(*[self._wait(n) for n in flying])
            while d["state"] == "running" and self._failed() is None:
                waiting = [n for n in d["nodes"] if n["state"] == "waiting"]
                if not waiting:
                    break
                head = waiting[0]
                if head["self"] or not any(n["state"] == "installed" for n in d["nodes"]):
                    # (no node runs the version yet: one at a time, this one is the first)
                    group = [head]
                    if not head["self"]:
                        for n in d["nodes"]:
                            n["canary"] = n is head
                else:
                    group = [n for n in waiting if not n["self"]][:d["batch"]]
                await asyncio.gather(*[self._node(n) for n in group])
        except Exception as e:  # (a bug must not leave it "running" for good)
            why = f"{type(e).__name__}: {e}"
            self.state.log(f"WARNING: updates: rollout {d['id']}: its run stopped: {why}")
            for n in d["nodes"]:
                if n["state"] in ("asked", "installing"):
                    n["state"], n["at"] = "failed", self.clock()
                    n["detail"] = "not waited for: the rollout's run stopped"
            await self._end(broken=_text(why))
            return
        await self._end()

    async def _node(self, n: dict[str, Any]) -> None:
        """Ask one node and wait for what becomes of it."""
        if n["self"]:
            if await self._install_own(n):
                await self._wait(n)
            return
        if not n.get("remote") and not self.state.config.cluster.active:
            await self._set(n, "skipped", "the LAN cluster is off on this node")
            return
        if await self._ask(n):
            await self._wait(n)

    def _target(self, n: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Where the node `n` is now (the fleet view's target at its address)."""
        return next((t for t in self.state.cluster.all_targets()
                     if peer_addr(t["ip"], t["port"]) == n["addr"]), None)

    async def _local(self, n: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The node's /api/cluster/local, asked now; None when it does not answer, or a
        node with another id answers at its address. A remote node: the same made of its
        REST API's answers (updates/fleet.py)."""
        if n.get("remote"):
            fleet = getattr(self.state, "fleet", None)
            return await fleet.payload(n["id"][len(REMOTE):]) if fleet is not None else None
        target = self._target(n)
        if target is None:
            return None
        cluster = self.state.cluster
        cluster.forget(target)
        data = await cluster.fetch_peer(target)
        if not isinstance(data, dict) or (data.get("id") or target.get("id")) != n["id"]:
            return None
        return data

    async def _ask(self, n: dict[str, Any]) -> bool:
        """Ask the node `n` to install the version: True once it took the request."""
        d = self._data or {}
        first = self.clock()
        again, sent = ASK_AGAIN, None   # sent: what it said before a request without answer
        while True:
            fleet = getattr(self.state, "fleet", None)
            local = await self._local(n)
            if n.get("remote"):   # (its REST API, with the token this node keeps for it)
                answer = await fleet.ask_install(n["id"][len(REMOTE):], d["version"],
                                                 force=bool(d["force"]), by=d["by"]) \
                    if fleet is not None else None
                target = None
            else:
                target = self._target(n) if local is not None else None
                answer = None
            if target is not None:
                answer = await self.state.cluster.post_peer(
                    target, PEER_PATH, {"version": d["version"], "rollout": d["id"],
                                        "force": "1" if d["force"] else "0"},
                    actor=d["by"], signed=True)
            if not isinstance(answer, dict):
                sent = sent or local
                if sent is not None and await self._took_it(n, sent, first + BUSY_MAX_S):
                    await self._set(n, "asked", "")
                    return True
                if sent is not None and self._stopping():
                    await self._set(n, "skipped", "not asked again: the rollout was stopped")
                    return False
                if sent is None or again <= 0:
                    await self._set(n, "skipped", "offline: it did not answer (signed)")
                    return False
                again -= 1
                continue
            if answer.get("ok") is True:
                n["asked_at"] = _number(answer.get("at"))
                await self._set(n, "asked", "")
                return True
            code = _text(answer.get("error"), 40) or "refused"
            detail = _text(answer.get("detail"))
            if code != "busy":
                await self._set(n, "skipped", f"{code}: {detail}" if detail else code)
                return False
            if self.clock() - first >= BUSY_MAX_S:
                await self._set(n, "skipped", f"busy for {BUSY_MAX_S / 60:.0f} minutes"
                                + (f": {detail}" if detail else ""))
                return False
            said = "busy" + (f": {detail}" if detail else "") + "; asked again in a minute"
            if n["detail"] != said:
                n["detail"] = said
                await self._save()
                self._log(n)
            await self.sleep(BUSY_RETRY_S)
            if self._stopping():
                await self._set(n, "skipped", "not asked: the rollout was stopped")
                return False

    async def _took_it(self, n: dict[str, Any], before: dict[str, Any], until: float) -> bool:
        """Whether the node `n`, whose answer to the request did not come, took it: its
        /api/cluster/local says so within BUSY_RETRY_S (it installs, or it ended an
        installation since `before`, its answer from before the request). "downloading"
        does not say it: a node downloads a release its check found for itself too, and is
        looked at until that ended (`until` at the latest). Then its "asked_at" (its own
        clock) is set just after the last installation it had before."""
        version = (self._data or {}).get("version")
        had = read_updates(before.get("updates")).get("last") or {}
        asked_at = (had.get("at") or 0.0) + 0.001
        end = self.clock() + BUSY_RETRY_S
        downloading, gone = False, False   # it said so; it does not answer now
        while self.clock() < end:
            if self._stopping():   # (it may still have taken it: not much longer)
                until = min(until, self.clock() + BUSY_RETRY_S)
                end = min(end, until)
            await self.sleep(POLL_S)
            data = await self._local(n)
            gone = data is None
            if data is None:
                continue
            updates = read_updates(data.get("updates"))
            last, install = updates.get("last") or {}, updates.get("install")
            ended = last.get("to") == version and (last.get("id"), last.get("at")) != (
                had.get("id"), had.get("at"))
            # (a download of its own that fails leaves "idle", an installation's "failed")
            if ended or install in ("installing", "waiting-restart") or (
                    downloading and install in (_install.FAILED, _install.ROLLED_BACK)):
                n["asked_at"] = asked_at
                return True
            if install == "downloading":
                downloading, end = True, min(self.clock() + BUSY_RETRY_S, until)
            elif downloading:
                return False   # (its own download, and it is over: asked again now)
        if downloading and gone:   # (maybe the installer's restart: waited for)
            n["asked_at"] = asked_at
            return True
        return False

    async def _install_own(self, n: dict[str, Any]) -> bool:
        """This node's own installation (last): True once it has started."""
        d = self._data or {}
        first = self.clock()
        while True:
            try:
                await self.state.updates.install(   # (live changes don't hold it up)
                    d["version"], by=f"rollout {d['id']} ({d['by']})", force=bool(d["force"]),
                    ip=self._ip, drop_live=True)
            except InstallRefused as e:
                if e.code != "busy" or self.clock() - first >= BUSY_MAX_S:
                    await self._set(n, "skipped", f"{e.code}: {_text(str(e))}")
                    return False
                said = f"busy: {_text(str(e))}; tried again in a minute"
                if n["detail"] != said:
                    n["detail"] = said
                    await self._save()
                    self._log(n)
                await self.sleep(BUSY_RETRY_S)
                if self._stopping():
                    await self._set(n, "skipped", "not asked: the rollout was stopped")
                    return False
                continue
            n["asked_at"] = self.clock()
            await self._set(n, "installing", "")
            return True

    async def _wait(self, n: dict[str, Any]) -> None:
        """Until the node `n` (asked, or installing) is decided, or NODE_TIMEOUT_S."""
        while True:
            if n["self"]:
                verdict = self._own_verdict(n)
            else:
                data = await self._local(n)
                verdict = self._verdict(n, data)
                if verdict is None and n["state"] == "asked" and (
                        data is None or read_updates(data.get("updates")).get("install")
                        == "installing"):
                    n["state"] = "installing"   # (handed over: it restarts; `at` unchanged)
                    await self._save()
                    self._log(n)
            if verdict is not None:
                await self._set(n, *verdict)
                return
            if self.clock() - float(n["at"]) >= NODE_TIMEOUT_S:
                await self._set(n, "failed", f"no answer within {NODE_TIMEOUT_S / 60:.0f} "
                                "minutes")
                return
            await self.sleep(POLL_S)

    def _verdict(self, n: dict[str, Any],
                 data: Optional[dict[str, Any]]) -> Optional[tuple[str, str]]:
        """What became of a peer's installation, by its /api/cluster/local answer `data`:
        (state, detail), or None while it is not decided (no answer: it restarts)."""
        if data is None:
            return None
        d = self._data or {}
        version = d["version"]
        updates = read_updates(data.get("updates"))
        last = updates.get("last")
        asked = n.get("asked_at") or 0.0
        if last is not None and last["to"] == version and (last["at"] or 0.0) >= asked:
            if last["state"] == _install.INSTALLED and data.get("version") == version:
                return "installed", ""
            if last["state"] == _install.ROLLED_BACK:
                return "rolled-back", (f"the update to {version} failed and was rolled back; "
                                       f"it runs {_text(data.get('version'), 40)} (its "
                                       "Settings → Updates and log say why)")
            if last["state"] == _install.FAILED:
                return "failed", (f"the update to {version} failed (its Settings → Updates "
                                  "and log say why)")
        if updates.get("install") in (_install.FAILED, _install.ROLLED_BACK) \
                and data.get("version") != version:
            return "failed", (f"its installation of {version} failed before the hand-over "
                              "(its Settings → Updates says why)")
        return None

    def _own_verdict(self, n: dict[str, Any]) -> Optional[tuple[str, str]]:
        """What became of this node's own installation (UpdateChecker.last(), and its
        install state), or None while it is not decided."""
        d = self._data or {}
        version = d["version"]
        updates = self.state.updates
        last = updates.last()
        asked = n.get("asked_at") or float(n["at"])
        if isinstance(last, dict) and last.get("to") == version \
                and (_number(last.get("at")) or 0.0) >= asked:
            why = _text(last.get("detail"))
            if last.get("state") == _install.INSTALLED and __version__ == version:
                return "installed", ""
            if last.get("state") == _install.ROLLED_BACK:
                return "rolled-back", why or f"the update to {version} was rolled back"
            if last.get("state") == _install.FAILED:
                return "failed", why or f"the update to {version} failed"
        st = updates.install_status(public=False)
        if st.get("state") in (_install.FAILED, _install.ROLLED_BACK) \
                and st.get("version") == version:
            return "failed", _text(st.get("detail")) or f"the update to {version} failed"
        started = _number(getattr(self.state, "started_at", None)) or 0.0
        if started > asked and __version__ != version and st.get("state") not in _UNDER_WAY:
            return "failed", (f"ser2netweb {__version__} runs again after the update to "
                              f"{version} was handed over")
        return None

    async def _set(self, n: dict[str, Any], state: str, detail: str) -> None:
        n["state"], n["detail"], n["at"] = state, _text(detail), self.clock()
        await self._save()
        self._log(n)

    def _log(self, n: dict[str, Any]) -> None:
        d = self._data or {}
        self.state.log(f"updates: rollout {d.get('id')}: {n['name']} ({n['addr']}): "
                       f"{n['state']}" + (f": {n['detail']}" if n["detail"] else ""))

    async def _end(self, broken: str = "") -> None:
        """How the rollout ended (`broken`: why its run stopped on an error)."""
        d = self._data
        if d is None:
            return
        bad = self._failed()
        if broken:
            d["state"], d["detail"] = "failed", f"the rollout's run stopped: {broken}"
            rest = "not asked: the rollout's run stopped"
        elif bad is not None:
            d["state"] = "failed"
            d["detail"] = f"{bad['name']} ({bad['addr']}) {bad['state']}" + (
                f": {bad['detail']}" if bad["detail"] else "")
            rest = f"not asked after {bad['name']} {bad['state'].replace('-', ' ')}"
        elif d["state"] == "stopping":
            d["state"], rest = "stopped", "not asked: the rollout was stopped"
        else:
            d["state"], rest = "done", ""
        for n in d["nodes"]:
            if n["state"] == "waiting":
                n["state"], n["detail"], n["at"] = "skipped", rest, self.clock()
                self._log(n)
        d["ended_at"] = self.clock()
        await self._save()
        c = counts(d)
        tally = ", ".join(f"{k} {v}" for k, v in c.items() if v)
        self._audit("local", "update_rollout_end",
                    f"{d['version']}: {d['state']} ({tally}) (rollout {d['id']})"
                    + (f": {d['detail']}" if d["state"] == "failed" else ""), d["by"])
        self.state.log(f"updates: rollout {d['id']} of ser2netweb {d['version']} ended: "
                       f"{d['state']} ({tally})"
                       + (f"; {d['detail']}" if d["state"] == "failed" else ""))
        if d["state"] == "failed":
            notifier = getattr(self.state, "notifier", None)
            if notifier is not None:
                notifier.emit("update_failed", f"rollout:{d['id']}", "",
                              f"the rollout of {d['version']} stopped: {d['detail']}")

    # ---- the file ----
    async def _save(self) -> None:
        """Write rollout.json as the rollout is now (one write at a time, the latest
        last)."""
        if self._saving is None:
            self._saving = asyncio.Lock()
        async with self._saving:
            if self._data is None:
                return
            snapshot = copy.deepcopy(self._data)
            try:
                await self.offload(self._write, snapshot)
                self._save_failed = False
            except OSError as e:
                if not self._save_failed:
                    self._save_failed = True
                    self.state.log(f"WARNING: updates: {_install.ROLLOUT_FILE} could not be "
                                   f"written ({e.strerror or e}): after a restart the "
                                   "rollout is not continued")

    def _write(self, data: dict[str, Any]) -> None:
        os.makedirs(_install.updates_dir(self.state.data_dir), mode=0o700, exist_ok=True)
        _install.write_json(self.path, data)

    def _audit(self, ip: str, action: str, detail: str, user: str = "") -> None:
        audit = getattr(self.state, "audit", None)
        if audit is not None:
            audit(ip, action, detail, user=user)


def _node_label(cfg: Any) -> str:
    from ..config import node_label

    return _text(node_label(cfg.admin_ui))
