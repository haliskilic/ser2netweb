"""LAN cluster: the unified fleet view, remote start/stop/restart and remote edit, the
update relay and the fleet rollout of an update.

Two kinds of endpoint live here. Peer-facing ones (``/api/cluster/local``,
``/control``, ``/mapping-data``, ``/mapping-save``, ``/mapping-save-default``,
``/mapping-revert``, ``/update``, ``/update/file/...``, ``/update/install``, ``/history``
(the traffic history read through another node: signed only)) are called by
OTHER nodes and are authenticated by the shared cluster key, not a session or an API
token: a request signed with it (or, from a node running 2.8.0 or older while legacy
authentication is on, the raw key; never for ``/update/install``), and their replies are
signed for that request (a relayed file's is not: its SHA-256 is the manifest's).
Browser-facing ones (status, ``control-peer``, ``peer-form``, ``peer-save``,
``live-peer``) need a signed-in operator and proxy to a peer the browser names by host +
port: it must be a discovered or configured peer, and the call goes to that peer's own
address and scheme; the rollout's (``rollout``, ``rollout-form``, ``rollout/stop``) need a
signed-in admin.
"""
from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, TypedDict

from markupsafe import escape
from starlette.datastructures import ImmutableMultiDict
from starlette.responses import (
    HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse,
)

from ... import __version__, changes, live
from ...config import (
    ConfigError, MappingConfig, host_port, mapping_revision, node_label, peer_host, trace_file_name,
)
from ...engine import netinfo, portlist
from ...history.capture import peer_user
from ...history.manager import mapping_key
from ...engine.cluster import (ACTOR_FIELD, ACTOR_MAX, ACTOR_NODE_FIELD, AUTH_HEADER, AUTH_SCHEME,
                               REFUSALS, peer_addr, peer_port, peer_url)
from ...i18n import _
from ...updates import fleet as _fleet
from ...updates import policy as _policy
from ...updates import relay
from ...updates import rollout as _rollout
from ...updates.rollout import RolloutRefused
from ...updates.service import DOWNLOAD_MODES, InstallRefused
from .. import auth
from ..starlette_compat import Route
from . import ops
from .common import (
    Ctx, LiveTable, bytesize, csrf_failed, current_user, domid, has_role, notice,
    person_acts, plain_text, read_form, reason, start_failed,
)
from .forms import (
    _TEXT_INPUTS, MQTT_PASSWORD_CLEAR, MQTT_PASSWORD_WRITE_ONLY, _build_mapping_dict,
    _parse_modbus_points, blocks_not_read, form_context, mapping_for_rerender,
    mqtt_password_from_form, text_shown,
)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.routing import BaseRoute

    from ...engine.cluster import PeerAuth
    from .forms import Form

# The mapping form's own field names (bare ones + these prefixes). cluster_peer_save
# forwards only these to a peer, so a value the browser adds beyond the form is never
# relayed with the shared key.
_PEER_FORM_FIELDS = {"id", "name", "kind", "enabled", "rev",
                     "save_default"}   # (3.4.0: "Apply and save as default")
_PEER_FORM_PREFIXES = ("serial_", "network_", "opt_", "mqtt_", "modbus_")
# Not forwarded as posted: the MQTT password goes as the value to store (_peer_save_fields)
_PEER_PASSWORD_FIELDS = {"mqtt_password", MQTT_PASSWORD_WRITE_ONLY, MQTT_PASSWORD_CLEAR}
# A peer request's body (at most a mapping form) is far smaller; a larger one is refused
# (413) before it is read.
PEER_MAX_BODY = 1024 * 1024
# a fleet rollout's install request: the release, the rollout's id; who acted, as written
_RELEASE = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}")
_ROLLOUT_ID = re.compile(r"[0-9a-f]{16}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


# Fields a node before 2.8.1 sets from every form it saves (it has no presence marker
# for them), which this node's form leaves out for a Modbus gateway (it doesn't use
# them): forwarded with the peer's stored values, so the edit doesn't reset them there.
#   form field -> (config section, attribute)
_READ_BEFORE_2_8_1 = {
    "opt_banner": ("options", "banner"),
    "opt_closeon": ("options", "closeon"),
    "network_client_queue_max": ("network", "client_queue_max"),
}


def _peer_version(version: object) -> tuple[int, int, int] | None:
    """(2, 8, 1) for a peer's reported "2.8.1" ("v2.8.1", "2.8.1rc1" ...); None when it
    reports none (a node before 2.6.0) or something else."""
    parts = re.findall(r"\d+", version if isinstance(version, str) else "")
    if len(parts) < 2:
        return None
    major, minor, patch = (int(p) for p in (parts + ["0"])[:3])
    return major, minor, patch


def _peer_older(version: object, than: tuple[int, int, int]) -> bool:
    """True when a peer's reported version is older than *than*, or unknown."""
    v = _peer_version(version)
    return v is None or v < than


# What other nodes may ask this one to do with its mappings: its /api/cluster/local and
# mapping-data answers list them as "caps" (nodes before 2.9.0 send none, see peer_caps).
# "live-settings" (3.4.0, ser2netweb/live.py): a change of its mappings is live until saved
# as default; its rows say how they differ from the default ("live_change", and
# "live_changes" in /api/cluster/local), and it takes mapping-save-default and
# mapping-revert (signed as mapping-save) and a mapping form's save_default.
LIVE_CAP = "live-settings"
CAPS = ("control", "edit", LIVE_CAP)
# what else its /api/cluster/local answer says it has: "can" - CAN buses (3.2.0), a short
# row of each in "can_buses" (a key of its own: never in "mappings", which older nodes
# would offer to start and stop); "updates" - its update checks (3.3.0): "updates" has the
# mode, the state and the version found (UpdateChecker.summary); "rollout" - it takes a
# fleet rollout's install request (POST /api/cluster/update/install, signed only; 3.3.0);
# "update-rings" - its "updates" says its update ring ("ring": early / main), which the
# main-ring nodes go by (updates/policy.py, ring_gate; 3.5.0); "fleet" - it takes a Fleet
# updates page's check and approval (POST /api/cluster/update/check, .../approve, signed
# only, while its updates.allow_peer_install is on: "updates": {"peer_manage"}; 3.5.0);
# "history" - its traffic history is read through other nodes (POST /api/cluster/history,
# signed only: routes/history_nodes.py; 3.6.0)
NODE_CAPS = ("can", "updates", _rollout.CAP, _policy.RING_CAP, _fleet.PEER_CAP, "history")


class MappingRow(TypedDict):
    """One mapping in a node's /api/cluster/local answer (NodePayload)."""
    id: str
    name: str
    enabled: bool
    kind: str          # _mapping_kind_label
    endpoint: str      # _mapping_endpoint
    serial: str
    state: str
    link: str          # connect-out: connecting / up / down
    client_count: int
    bytes_in: int
    bytes_out: int
    live_change: str | None   # (3.4.0) null, "changed" or "added" (live.mapping_change)


class _NodeExtras(TypedDict, total=False):
    """What a node's /api/cluster/local answer has only at times."""
    can_buses: list[dict[str, Any]]   # (3.2.0+, only while it has CAN buses; 3.4.0: each
                                      # with its live_change)
    updates: dict[str, Any]           # (3.3.0+) UpdateChecker.summary()
    live_changes: dict[str, Any]      # (3.4.0) live.LiveChanges.to_json(): also what was
                                      # deleted live (change "removed")


class NodePayload(_NodeExtras):
    """A node's /api/cluster/local answer, which the fleet view of every other node reads
    (_node_from: a peer of any version may leave keys out or send others)."""
    id: str
    name: str
    ip: str
    port: int
    scheme: str
    version: str
    caps: list[str]
    uptime_s: int
    mapping_count: int
    running_count: int
    mappings: list[MappingRow]


def peer_caps(payload: object) -> frozenset[str]:
    """What a peer can be asked to do, by its /api/cluster/local answer: its "caps" list
    (2.9.0+), else what its version could do: start/stop/restart ("control") since 2.6.0,
    edit since 2.6.1; a node before 2.6.0 reports no version and can only be shown."""
    if not isinstance(payload, dict):
        return frozenset()
    caps = payload.get("caps")
    if isinstance(caps, list):
        return frozenset(c for c in caps if isinstance(c, str))
    v = _peer_version(payload.get("version"))
    if v is None or v < (2, 6, 0):
        return frozenset()
    return frozenset({"control"} if v < (2, 6, 1) else {"control", "edit"})


def node_updates(value: object) -> dict[str, Any]:
    """A peer's "updates" (3.3.0+) as the fleet view shows it: its mode, state, the version
    it found and what kind of release that is; for a fleet rollout also whether its
    installer restarts it, its install and auto states, whether the release waits for an
    approval, its last installation and whether it takes a peer's install request, and its
    update ring (rollout.read_updates); {} from an older node (or nonsense), and false /
    "" / None for what an older node of 3.3.0 or later leaves out."""
    return _rollout.read_updates(value)


def ring_ahead(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """When the nodes run different versions only because the update rings work (3.5.0):
    the main ring's nodes all run one version and every node that runs another is in the
    early ring and runs a newer one — {"main": that version, "early": the early nodes'
    versions, oldest first}; None otherwise (the fleet view warns then)."""
    online = [n for n in nodes if n.get("online") and isinstance(n.get("version"), str)]
    early = {n["version"] for n in online if (n.get("updates") or {}).get("ring") == "early"}
    main = {n["version"] for n in online if (n.get("updates") or {}).get("ring") != "early"}
    if len(main) != 1 or not early or early == main:
        return None
    (base,) = main
    mine = _peer_version(base)
    if mine is None or any((_peer_version(v) or (0, 0, 0)) < mine for v in early):
        return None
    ahead = sorted(early - main, key=lambda v: _peer_version(v) or (0, 0, 0))
    return {"main": base, "early": ahead} if ahead else None


def node_live(payload: object) -> dict[str, Any]:
    """What the fleet view shows of a node's live changes (3.4.0, its "live_changes"):
    "count" and the mappings deleted live ("removed": [{"id", "name"}], which its
    "mappings" no longer has); a count of 0 and none from an older node (or nonsense)."""
    data = payload.get("live_changes") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {"count": 0, "removed": []}
    count = data.get("count")
    rows = data.get("mappings")
    removed = [{"id": r["id"], "name": r.get("name") if isinstance(r.get("name"), str)
                else r["id"]} for r in rows if isinstance(r, dict)
               and r.get("change") == "removed" and isinstance(r.get("id"), str) and r["id"]
               ] if isinstance(rows, list) else []
    return {"count": count if isinstance(count, int) and not isinstance(count, bool) else 0,
            "removed": removed[:500]}


def _version_label(version: object) -> str:
    """How a peer's version compares to this node's: "older", "newer" or ""."""
    v, mine = _peer_version(version), _peer_version(__version__)
    if v is None or mine is None or v == mine:
        return ""
    return "older" if v < mine else "newer"


def _leaves(d: dict, path: str = "") -> Iterator[tuple[str, Any]]:
    """(path, value) of every setting in a mapping dict: "serial.advanced.nobreak",
    "modbus_poll.points[2].fn"; a USB identity (match) is one value."""
    for k, v in d.items():
        p = path + k
        if isinstance(v, dict) and k != "match":
            yield from _leaves(v, p + ".")
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            for i, x in enumerate(v):
                yield from _leaves(x, f"{p}[{i}].")
        else:
            yield p, v


def not_kept(sent: MappingConfig, stored: dict) -> list[str]:
    """The settings of the mapping a peer stores after a fleet-view save (its mapping-data
    *stored*, in the peer's own schema) that differ from what this node sent (*sent*: the
    forwarded fields as this node's save parses them). Only settings the peer has are
    compared; the trace (stored as the peer's own value), a timed capture's end (the peer's
    own too) and the id are left out."""
    mine = dict(_leaves(sent.to_dict()))
    theirs = dict(_leaves(MappingConfig.from_dict(stored).to_dict()))
    have = {p for p, _v in _leaves(stored)}
    return [p for p in sorted(have) if p not in ("id", "options.trace_both", "options.trace_until")
            and p in mine and mine[p] != theirs.get(p)]


def _match_unknown(sent: MappingConfig, ports: object) -> set[str]:
    """The USB identities (not_kept's names) of the mapping sent to a peer that only the peer
    can tell: a port that is not in its list (*ports*) by name may be a link of its own
    (/dev/plc1, a udev SYMLINK), which leads to an adapter there and to nothing here."""
    listed = [p for p in ports if isinstance(p, dict)] if isinstance(ports, list) else []
    return {f"{name}.match" for name, side in (("serial", sent.serial), ("serial_b", sent.serial_b))
            if portlist.find(listed, side.port) is None}


def _peer_below_2_8(version: object) -> bool:
    """True when a peer's reported version is older than 2.8 (or unknown): such a node
    stores a trace file name as a path and opens it, so it must not be handed a new one."""
    return _peer_older(version, (2, 8, 0))


def _peer_save_fields(form: ImmutableMultiDict[str, str], peer_mapping: object,
                      peer_version: object) -> tuple[list[tuple[str, str]] | None, str | None]:
    """The fields cluster_peer_save forwards to a peer's key-guarded mapping-save, or an
    error to show instead. Only the known mapping-form fields are forwarded (never a raw
    value the browser added), the submission is validated locally (so a URL serial port
    never reaches the peer), and the trace file is reduced to a sanitised name — kept as
    the peer stored it when unchanged, and refused as a new name for a pre-2.8 peer. The
    form never had the peer's MQTT password in it: the password to store is sent, the one
    the peer has when the field was left blank (a peer of any version stores what it gets).
    A one-line field posted back unchanged keeps the peer's stored value (line breaks
    the field can't show), and a peer before 2.8.1 gets its stored values for the fields
    it reads from every form but this form leaves out (_READ_BEFORE_2_8_1).
    `peer_mapping`: the mapping of the peer's mapping-data answer, as it came (a section
    of it that is not an object counts as empty). Returns (fields, None) or (None, error)."""
    if not peer_mapping:
        return None, _("This mapping no longer exists on the peer; reload the fleet view.")
    if not isinstance(peer_mapping, dict):
        return None, _("Could not load the peer's mapping.")

    def stored(section: str, attr: str) -> Any:
        values = peer_mapping.get(section)
        return values.get(attr) if isinstance(values, dict) else None

    try:
        # the points as strictly as the peer reads them: an older peer would store a
        # top-level object as no points
        _parse_modbus_points(form.get("modbus_points", ""), strict=True)
        mapping = MappingConfig.from_dict(_build_mapping_dict(form, strict=False))
        # the certificate and key are files of the peer: it looks for them when it saves
        mapping.network.tls_cert = mapping.network.tls_key = ""
        mapping.validate_input()
    except (ValueError, ConfigError) as e:
        return None, str(e)
    peer_raw = str(stored("options", "trace_both") or "").strip()
    submitted = form.get("opt_trace_both", "").strip()
    if submitted == trace_file_name(peer_raw):
        out_trace = peer_raw  # unchanged: keep the peer's own stored value (legacy path too)
    else:
        out_trace = trace_file_name(submitted)
        if out_trace and _peer_below_2_8(peer_version):
            return None, _("This cluster node is older than 2.8 and would store a trace file "
                           "name as a path. Upgrade it to 2.8 or newer before setting a trace "
                           "file for it here.")
    stored_password = str(stored("mqtt", "password") or "")
    unchanged = {field: value for field, (section, attr) in _TEXT_INPUTS.items()
                 if isinstance(value := stored(section, attr), str)
                 and form.get(field) == text_shown(field, value)}
    fields = [(k, unchanged.get(k, v)) for k, v in form.multi_items()
              if k != "opt_trace_both" and k not in _PEER_PASSWORD_FIELDS
              and (k in _PEER_FORM_FIELDS or k.startswith(_PEER_FORM_PREFIXES))]
    fields.append(("opt_trace_both", out_trace))
    fields.append(("mqtt_password", mqtt_password_from_form(form, stored_password)))
    if _peer_older(peer_version, (2, 8, 1)):
        fields += [(field, str(value)) for field, (section, attr) in _READ_BEFORE_2_8_1.items()
                   if field not in form and (value := stored(section, attr)) is not None]
    return fields, None


def _peer_actor(a: PeerAuth | None, form: Form) -> str:
    """The user column of the audit record of a peer's remote action: "cluster-peer", or
    "cluster-peer:NODE/USER" when the request names who acted on the sending node — what
    that node says (it signed the request with the cluster key, so no one else could
    have), never an account of this node. Only a signed request's name is taken: a node
    running 2.8.0 or older sends the raw key, unsigned, and never a name."""
    user = plain_text(form.get(ACTOR_FIELD), ACTOR_MAX)
    if a is None or a.legacy or not user:
        return "cluster-peer"
    node = re.sub(r"[\s/]+", "", plain_text(form.get(ACTOR_NODE_FIELD), 256))[:64]
    return f"cluster-peer:{node or a.sender[:16] or '?'}/{user}"


def _remote(target: dict, peer_id: object, mapping: MappingConfig, version: object = "") -> dict:
    """The fleet view's edit form for a peer's mapping: the peer's host + port it posts
    back (resolved again on save), the address it shows, and the id it is saved under.
    That is the id the peer itself keys the mapping by, sent back to it unchanged: a
    v2.7/v2.8 peer may keep an id that this node would not take (``mapping`` carries the
    id derived from it here, which that peer has never heard of). This node uses it only
    to address the mapping on the peer, never for a file or path of its own. A peer
    running another version than this node gets a note saying so."""
    if not isinstance(peer_id, str) or not peer_id:
        peer_id = mapping.id
    addr = peer_addr(target["ip"], target["port"])
    note = ""
    if (age := _version_label(version)) == "older":
        note = _("{0} runs version {1}, this node {2}: the settings {1} doesn’t have are left "
                 "out of this form. Upgrade every node to the same version "
                 "(docs/user-guide/cluster.md: Upgrading a cluster).").format(
                     addr, version, __version__)
    elif age == "newer":
        note = _("{0} runs version {1}, this node {2}: the settings only {1} has are not in "
                 "this form, and it keeps them as they are. Upgrade this node too "
                 "(docs/user-guide/cluster.md: Upgrading a cluster).").format(
                     addr, version, __version__)
    return {"host": target["ip"], "port": target["port"], "addr": addr, "id": peer_id,
            "version": version if isinstance(version, str) else "",
            "version_note": note, "live_settings": False}


def _peer_form(target: dict, mapping: MappingConfig, version: object, peer_id: object,
               data: object, posted: Form | None = None) -> dict:
    """form_context's arguments for a peer's mapping: its remote settings, the blocks a
    peer running *version* doesn't read left out, and the revision of the mapping its
    mapping-data answer (*data*) gave (2.9.0+). *posted*: the form to show again when the
    peer gave no answer: the revision and the live settings it was opened with."""
    rev = data.get("rev") if isinstance(data, dict) else ""
    remote = _remote(target, peer_id, mapping, version)
    remote["live_settings"] = LIVE_CAP in peer_caps(data)
    if posted is not None:
        rev = posted.get("rev", "")
        remote["live_settings"] = posted.get("peer_live_settings") == "1"
    return {"remote": remote, "hide": blocks_not_read(_peer_version(version)),
            "rev": rev if isinstance(rev, str) else "",
            "live_settings": remote["live_settings"], "live": _peer_live_box(data)}


def _peer_live_box(data: object) -> dict | None:
    """The live change of a peer's mapping (its mapping-data's "live_change" and
    "default", 3.4.0) as the form shows it (ops.live_box); None from an older peer."""
    if not isinstance(data, dict):
        return None
    change = data.get("live_change")
    if change not in (live.CHANGED, live.ADDED):
        return None
    default = data.get("default")
    return ops.live_box(change, default if isinstance(default, dict) else None,
                        data.get("mapping"))


def _peer_links(data: dict | None) -> dict:
    """The "links" of a peer's mapping-data (older peers send none), as {name: device}."""
    raw = (data or {}).get("links")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _mapping_kind_label(m: MappingConfig) -> str:
    if m.kind == "serialbridge":
        return "serial↔serial"
    return f"{m.network.mode}/{m.network.protocol}"


def _mapping_endpoint(m: MappingConfig) -> str:
    if m.kind == "serialbridge":
        return f"{m.serial.port} ↔ {m.serial_b.port}"
    if m.network.mode == "client":
        return f"→ {host_port(m.network.remote_host, m.network.remote_port)}"
    return f"{m.network.bind_shown}:{m.network.port}"


def _fmt_uptime(seconds: Any) -> str:
    try:
        s = int(max(0, seconds))
    except (TypeError, ValueError):
        return ""
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _sec = divmod(s, 60)
    # in the page's language
    if d:
        return _("{0}d {1}h").format(d, h)
    if h:
        return _("{0}h {1}m").format(h, m)
    return _("{0}m").format(m)



def _peer_done(action: str, name: str, addr: str) -> str:
    """What a start / stop / restart of the mapping `name` on the peer `addr` did."""
    if action == "start":
        return _("“{0}” started on {1}.").format(name, addr)
    if action == "stop":
        return _("“{0}” stopped on {1}.").format(name, addr)
    return _("“{0}” restarted on {1}.").format(name, addr)


def _fleet_snapshot(view: dict) -> tuple[object, dict[str, str] | None]:
    """(shape, counter spans) of the fleet view for LiveTable: the spans by the ids
    _cluster_body.html gives them. Without them (two rows with one id: a peer's odd
    mapping ids), the counters stay part of the shape."""
    spans: dict[str, str] | None = {}
    for n in view["nodes"]:
        for m in n.get("mappings") or ():
            key = "c-" + domid(f"{n.get('addr', '')}-{m.get('id', '')}") + "-bytes"
            if spans is None or key in spans:
                spans = None
                continue
            spans[key] = f"{bytesize(m.get('bytes_in', ''))} / {bytesize(m.get('bytes_out', ''))}"
    counters = ("bytes_in", "bytes_out") if spans is not None else ()
    nodes = [({k: v for k, v in n.items() if k not in ("uptime_s", "mappings")},   # (shown: uptime)
              [{k: v for k, v in m.items() if k not in counters} for m in n.get("mappings") or ()])
             for n in view["nodes"]]
    return (nodes, {k: v for k, v in view.items() if k != "nodes"}), spans


def why_not_text(code: str) -> str:
    """Why a node can't be in a fleet rollout (rollout.why_not's code), in the page's
    language."""
    return {
        "offline": _("offline or unreachable"),
        "unsigned": _("its link is not signed (a node running 2.8.0 or older, or one that "
                      "does not take this node’s cluster key)"),
        "old": _("it runs a version before 3.3.0, which can’t be updated from another node"),
        "off": _("its updates are off"),
        "no-restart": _("its installation does not install an update and restart by itself"),
        "current": _("it runs this version or a newer one"),
        "not-allowed": _("it does not take install requests from other nodes (Settings → "
                         "Updates on that node)"),
        "not-offered": _("this node’s update check does not offer this version"),
        "not-installable": _("this installation can’t install the update by itself now"),
        "monitor-only": _("it was added monitor only, or its token may not install updates"),
        "twice": _("it is another row’s node (the same node id): choose it once"),
        "gone": _("it is not one of the nodes any more"),
    }.get(code, code)


def rollout_refusal_text(e: RolloutRefused, version: str) -> str:
    """Why a fleet rollout was not started, in the page's language."""
    if e.code == "cluster-off":
        return _("The LAN cluster is off on this node.")
    if e.code == "busy":
        return _("A rollout is under way already: stop it or wait for its end.")
    if e.code == "not-found":
        return _("No node’s update check offers {0} now: open the form again.").format(version)
    if not e.nodes:
        return _("Choose one or more nodes.")
    return _("Not every node chosen can take {0} now: see why next to each one.").format(
        version)


def too_many_nodes_text(nodes: list[str]) -> str:
    """Why a rollout doesn't take that many nodes, in the page's language ("" when it does)."""
    if len(set(nodes)) <= _rollout.NODES_MAX:
        return ""
    return _("Choose at most {0} nodes at a time.").format(_rollout.NODES_MAX)


def _rollout_row(n: dict[str, Any]) -> dict[str, Any]:
    """A peer of the fleet view as rollout.why_not reads it."""
    return {"self": False, "online": bool(n.get("online")), "signed": n.get("auth") == "v2",
            "caps": list(n.get("caps") or ()), "updates": n.get("updates") or {},
            "version": n.get("version") or ""}


def routes(ctx: Ctx) -> list[BaseRoute]:
    state, render, client_ip = ctx.state, ctx.render, ctx.client_ip
    can_edit, is_anonymous = ctx.can_edit, ctx.is_anonymous
    require_peer_access = ctx.require_peer_access

    # ---------------- LAN cluster (federated view + remote control) ----------------
    def local_node_payload() -> NodePayload:
        """This node's identity, health and a status row per mapping — the unit other
        nodes aggregate. No secrets: just what the unified dashboard table shows."""
        cfg = state.config
        ip, port, scheme = state.cluster.advertised()
        statuses = state.supervisor.all_status()
        changes = live.live_changes(state)   # (live.py)
        maps: list[MappingRow] = []
        running = 0
        for m in cfg.mappings:
            st = statuses.get(m.id) or {}
            if st.get("state") == "running":
                running += 1
            maps.append({
                "id": m.id, "name": m.name, "enabled": m.enabled,
                "kind": _mapping_kind_label(m), "endpoint": _mapping_endpoint(m),
                "serial": m.serial.port,
                "state": st.get("state", "stopped"),
                "link": st.get("link", ""),  # connect-out: connecting / up / down
                "client_count": st.get("client_count", 0),
                "bytes_in": st.get("bytes_in", 0), "bytes_out": st.get("bytes_out", 0),
                "live_change": changes.mappings.get(m.id),
            })
        payload: NodePayload = {
            "id": cfg.instance_id, "name": node_label(cfg.admin_ui),
            "ip": ip, "port": port, "scheme": scheme,
            "version": __version__, "caps": [*CAPS, *NODE_CAPS],
            "uptime_s": int(time.monotonic() - state.started_mono),
            "mapping_count": len(maps), "running_count": running, "mappings": maps}
        if cfg.can_buses:  # (only with some: older nodes read no such key anyway)
            payload["can_buses"] = [{**b, "live_change": changes.can_buses.get(b["id"])}
                                    for b in state.can.summary()]
        payload["updates"] = state.updates.summary()
        payload["live_changes"] = changes.to_json()
        return payload

    async def _peer_auth(request: Request) -> tuple[PeerAuth | None, JSONResponse | None]:
        """The one check every key-guarded endpoint makes: (auth, None) when the request
        is signed with this node's cluster key for this node (or carries the raw key of a
        node running 2.8.0 or older while that is allowed), else (None, the 403 to answer). A refusal
        is logged and audited, and raw-key use logged, once per change per address - a
        peer with another key polls every few seconds."""
        ip = client_ip(request)
        # only a signed request's body is read here (its signature covers it): any other
        # request is decided on its headers, before its body is read
        body = await request.body() if request.headers.get(AUTH_HEADER) is not None else b""
        a = state.cluster.check_request(
            request.method, request.scope.get("path", ""),
            request.scope.get("query_string", b"").decode("latin-1"), body, request.headers, ip)
        where = f"{request.method} {request.url.path}"
        if a.ok:
            if a.again:
                state.log(f"cluster: requests from {ip} are accepted again")
            if a.legacy and a.first:
                state.log(f"cluster: {ip} sent the cluster key unsigned (a node running 2.8.0 or older) "
                          "— upgrade it, then turn legacy authentication off")
            return a, None
        if a.first:
            state.log(f"cluster: refused {where} from {ip}: {REFUSALS.get(a.reason, a.reason)}")
            state.audit(ip, "cluster_auth_failed", f"{where}: {a.reason}", user="cluster-peer")
        return None, _peer_json(a, {"error": "forbidden", "reason": a.reason}, 403)

    def _peer_json(a: PeerAuth | None, payload: object, status_code: int = 200) -> JSONResponse:
        """A peer-facing JSON answer; for a signed request (also a refusal of one with a
        valid signature) signed for that request, so the caller can trust it."""
        resp = JSONResponse(payload, status_code=status_code)
        resp.headers[AUTH_HEADER] = state.cluster.reply_auth(a, status_code, bytes(resp.body))
        return resp

    async def cluster_local(request: Request) -> Response:
        """Peer-facing: returns this node's mappings to another cluster node that
        presents the matching shared key. Guarded by the key, not a user session
        (added to PUBLIC_PATHS) — read-only, exposes no credentials."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        return _peer_json(a, local_node_payload())

    def _node_from(target: dict, data: dict | None) -> dict:
        """Build a fleet-table node entry from a fetch target + the peer's payload
        (data is None when the peer is unreachable). The address shown, the Open link
        and the actions are the target's - where this node found the peer: its beacon
        or its manual entry - never the address the peer reports for itself. That one
        differs behind NAT or Docker, for a peer entered by name and for one that could
        not tell its LAN address; it is shown only as information."""
        ip, port, scheme = target["ip"], target["port"], target["scheme"]
        base = {"self": False, "source": target.get("source", "auto"),
                "ip": ip, "port": port, "scheme": scheme, "addr": peer_addr(ip, port),
                **state.cluster.peer_state(target)}   # auth / problem / previous_key
        with contextlib.suppress(ValueError):
            base["url"] = peer_url(scheme, ip, port)
        if not data:
            return {**base, "online": False, "id": target.get("id", ""),
                    "name": target.get("name", base["addr"]),
                    "uptime": "", "version": "", "mapping_count": 0, "running_count": 0,
                    "mappings": [], "caps": frozenset(), "age": "", "updates": {},
                    "live": node_live(None)}
        maps = data.get("mappings")
        maps = [m for m in maps if isinstance(m, dict)] if isinstance(maps, list) else []
        own_ip, own_port = peer_host(data.get("ip", "")), peer_port(data.get("port"))
        if own_ip and own_port and peer_addr(own_ip, own_port) != base["addr"]:
            base["reported"] = peer_addr(own_ip, own_port)
        version = data.get("version", "")
        buses = data.get("can_buses")
        base["can_buses"] = [b for b in buses if isinstance(b, dict)] if isinstance(
            buses, list) else []
        base["updates"] = node_updates(data.get("updates"))
        base["live"] = node_live(data)
        return {**base, "online": True, "id": data.get("id", target.get("id", "")),
                "name": data.get("name", base["addr"]),
                "uptime": _fmt_uptime(data.get("uptime_s", 0)), "version": version,
                "mapping_count": data.get("mapping_count", len(maps)),
                "running_count": data.get("running_count", 0), "mappings": maps,
                "caps": peer_caps(data), "age": _version_label(version)}

    fleet = LiveTable(ctx, "_cluster_body.html")

    async def cluster_status(request: Request) -> Response:
        """Aggregated view for the browser: local node + every discovered/manual peer,
        fetched server-side with the shared key. Renders the unified table."""
        if not state.config.cluster.active:
            return await ctx.arender(request, "_cluster_body.html", nodes=[],
                                     can_edit=can_edit(request), discovery_error="")
        local = local_node_payload()
        nodes = [{**local, "self": True, "online": True, "source": "self",
                  "addr": peer_addr(local["ip"], local["port"]),
                  "uptime": _fmt_uptime(local["uptime_s"]),
                  "updates": node_updates(local.get("updates")), "live": node_live(local)}]
        # refreshed every 5 s: 204 while the fleet view is what the browser shows already,
        # only the In / Out counters when only they changed (see LiveTable)
        if is_anonymous(request):  # other nodes' data needs a real login here
            view: dict[str, Any] = {"nodes": nodes, "can_edit": False, "discovery_error": "",
                                    "peers_hidden": True}
            return await fleet.answer(request, lambda: _fleet_snapshot(view), **view)
        targets = state.cluster.all_targets()
        results = await asyncio.gather(*[state.cluster.fetch_peer(t) for t in targets]) \
            if targets else []
        for t, data in zip(targets, results, strict=False):
            nodes.append(_node_from(t, data))
        c = state.cluster
        versions = {n["version"] for n in nodes if n["online"] and isinstance(n["version"], str)}
        notes = {"copies": c.copies(), "shared": c.shared_ids(), "other_key": c.other_key_nodes(),
                 "legacy": c.legacy_nodes(),
                 "versions": sorted(versions, key=lambda v: _peer_version(v) or (0, 0, 0))
                 if len(versions) > 1 or "" in versions else [], "ahead": ring_ahead(nodes)}
        if notes["ahead"]:   # (the update rings at work: a note instead of the warning)
            notes["versions"] = []
        view = {"nodes": nodes, "can_edit": can_edit(request),
                "discovery_error": state.cluster.discovery_error, "notes": notes,
                "rollout_ui": _rollout_ui(request, nodes)}
        return await fleet.answer(request, lambda: _fleet_snapshot(view), **view)

    def is_admin(request: Request) -> bool:
        return has_role(current_user(request), "admin") and not is_anonymous(request)

    def _rollout_ui(request: Request, nodes: list[dict]) -> dict[str, Any] | None:
        """What the panel offers an admin about a fleet rollout: the one under way or the
        last one ("brief"), and the version "Update nodes…" offers when a node can take
        it ("offer"; "" while a rollout runs or no node can)."""
        if not is_admin(request):
            return None
        rows = [state.rollout.own()] + [_rollout_row(n) for n in nodes if not n["self"]]
        version = _rollout.default_version(rows)
        can = bool(version) and not state.rollout.running() and any(
            not _rollout.why_not(r, version) for r in rows)
        return {"brief": state.rollout.brief(), "offer": version if can else ""}

    async def cluster_control(request: Request) -> Response:
        """Peer-facing remote control: another cluster node (presenting the shared key)
        asks us to start/stop/restart one of OUR mappings. Key-guarded, no session."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        form = await read_form(request)
        mid, action = form.get("mapping_id", ""), form.get("action", "")
        if action not in ("start", "stop", "restart"):
            return _peer_json(a, {"error": "bad_action"}, 400)
        res = await ops.apply_action(state, mid, action, peer_user(_peer_actor(a, form)))
        if not res.found:
            return _peer_json(a, {"error": "Mapping not found"}, 404)
        if res.error is not None:  # not saved, nothing changed: the controlling node says why
            return _peer_json(a, {"ok": False, "error": str(res.error)}, 400)
        name = res.name
        ip = client_ip(request)
        state.log(f"cluster: remote {action} of '{name}' from {ip}")
        state.audit(ip, f"cluster_remote_{action}", f"{name} (live)", user=_peer_actor(a, form))
        # start_error: why it did not start; changed: False when it ran (or was stopped)
        # already (both ignored by nodes older than 2.9)
        why = start_failed(state, mid) if action != "stop" else ""
        return _peer_json(a, {"ok": True, "name": name, "changed": res.changed,
                              **({"start_error": why} if why else {})})

    def _no_answer(target: dict, what: str, action: str) -> str:
        """A change sent to a peer whose answer did not come (it may have been made): logged,
        and the fleet view asks that peer again. Returns the peer's address."""
        state.cluster.forget(target)
        addr = peer_addr(target["ip"], target["port"])
        state.log(f"cluster: sent {action} to {addr} for {what!r}: no answer in time, so it "
                  "is not known whether it was done")
        return addr

    def _unanswered(request: Request, target: dict, mid: str, action: str,
                    record: str) -> Response:
        """The answer to the browser for a remote action whose outcome is not known."""
        addr = _no_answer(target, mid[:64], action)
        ctx.audit(request, record, f"{addr}/{mid[:64]}: no answer in time")
        return PlainTextResponse(
            _("No answer from {0} in time: it may have done it, or still be doing it. Look at "
              "the mapping’s state before you try again.").format(addr),
            status_code=504, headers={"HX-Trigger": "refreshCluster"})

    async def cluster_control_peer(request: Request) -> Response:
        """Browser-facing proxy: an operator on THIS node controls a mapping on a peer.
        The peer must be a discovered or configured one (so the browser can't aim this
        at an arbitrary host); the call goes to its address with the shared key."""
        if deny := require_peer_access(request):
            return deny
        form = await read_form(request)
        action, mid = form.get("action", ""), form.get("mid", "")
        if action not in ("start", "stop", "restart"):
            return PlainTextResponse(_("Unknown action"), status_code=400)
        target = _peer_target(form.get)
        if isinstance(target, PlainTextResponse):
            return target
        res = await state.cluster.control_peer(target, mid, action, actor=ctx.actor(request))
        if res and res.get("unanswered"):
            return _unanswered(request, target, mid, action, f"cluster_control_{action}")
        if not res or not res.get("ok"):
            why = res.get("error") if res and res.get("ok") is False else None
            if isinstance(why, str) and why:  # a 2.9+ peer that could not save the change
                return PlainTextResponse(_("The peer did not accept the command: {0}").format(
                    why[:500]), status_code=502)
            return PlainTextResponse(_("Peer did not accept the command "
                                       "(unreachable or rejected)."), status_code=502)
        state.cluster.forget(target)   # the refresh this triggers shows the new state
        addr = peer_addr(target["ip"], target["port"])
        name = str(res.get("name", mid))
        state.log(f"cluster: sent {action} to {addr} for '{name}'")
        ctx.audit(request, f"cluster_control_{action}", f"{addr}/{name}")
        why = res.get("start_error")   # from a 2.9+ peer
        why, raw = reason(why) if isinstance(why, str) else ("", "")
        note = (notice(_("“{0}” on {1} could not start: {2}").format(name, addr, why), "warn",
                       detail=raw)
                if why else notice(_peer_done(action, name, addr)))
        return Response("", headers={"HX-Trigger": "refreshCluster", **note})

    # ---- remote EDIT: peer renders no UI; THIS node renders the form (so the CSRF
    #      token + form action belong to the browser's session) and proxies the save.
    async def cluster_mapping_data(request: Request) -> Response:
        """Peer-facing: a mapping's full config + this node's serial ports + IP
        candidates, so the controlling node can render the edit form, and which listed port
        the mapping's ports lead to when one is a link elsewhere (/dev/serial0; "links",
        which only this node can tell). Key-guarded."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        cfg = state.config
        m = cfg.get_mapping(request.query_params.get("mid", ""))
        if not m:
            return _peer_json(a, {"error": "not_found"}, 404)
        ports = await state.ports.current()
        # (nodes before 2.9.0 read only mapping, ports and ips; "rev" goes back with the
        # form, so this node can tell whether the mapping changed since)
        saved = live.saved_mapping(state, m.id)
        return _peer_json(a, {"mapping": m.to_dict(), "ports": ports,
                              "ips": netinfo.list_ip_candidates(),
                              "links": portlist.links(ports, (m.serial.port, m.serial_b.port)),
                              "version": __version__, "caps": list(CAPS),
                              "rev": mapping_revision(cfg.secret_key, m),
                              # (3.4.0) how it differs from its default, and the default
                              "live_change": live.mapping_change(state, m.id),
                              "default": saved.to_dict() if saved is not None else None})

    async def cluster_mapping_save(request: Request) -> Response:
        """Peer-facing: validate + persist + apply an edited mapping on THIS node, run
        from the same form the controlling node rendered. Key-guarded."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        form = await read_form(request)
        ok, msg, saved = await ops.save_mapping_from_form(state, form,
                                                          peer_user(_peer_actor(a, form)))
        if not ok or saved is None:
            return _peer_json(a, {"ok": False, "error": msg}, 400)
        ip = client_ip(request)
        actor = _peer_actor(a, form)
        state.log(f"cluster: remote edit of '{msg}' from {ip}")
        state.audit(ip, "cluster_remote_save", f"{msg} (live)", user=actor)
        # "Apply and save as default" (3.4.0): refused, the change stays live
        out: dict[str, Any] = {"ok": True, "name": msg, "saved": False}
        if form.get("save_default") == "1":
            changes.act_as(actor)   # (the change history's author: who acted on that node)
            try:
                await live.save_default(state, mappings=[saved.id], can_buses=(), ip=ip,
                                        user=actor, actor=peer_user(actor))
                out["saved"] = True   # (it is the default now: config.json may have it so)
            except (live.UnknownIds, ConfigError) as e:
                out["save_error"] = ops.live_refusal(e)
        # start_error: why it did not start (ignored by nodes older than 2.9)
        if saved.start_error:
            out["start_error"] = saved.start_error
        # replaced: what the save itself put back to its default, since it can't apply to
        # the mode or protocol chosen (3.12.1; older nodes ignore it)
        stored = state.config.get_mapping(saved.id)
        replaced = [n for n in stored.input_notes if n.kind == "replaced"] \
            if stored is not None else []
        if replaced:
            state.log(f"mapping '{msg}': " + "; ".join(n.text() for n in replaced))
            out["replaced"] = [n.warning for n in replaced if n.warning][:20]
        return _peer_json(a, out)

    async def _cluster_live(request: Request, save: bool) -> Response:
        """Peer-facing (3.4.0): save one of OUR mappings as default, or put it back to
        default, for another cluster node (its fleet view's buttons); also one deleted
        live. Key-guarded, signed requests only (a node that can ask this signs: the raw
        key of a node running 2.8.0 or older is refused, as for /update/install). 200
        {"ok": true, "name", "change" (what it had), "saved", "failed"}, 400 {"ok": false,
        "error"} (post_peer passes a 400 on)."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        if a is None or a.legacy:
            return _peer_json(a, {"error": "forbidden", "reason": "signed-only"}, 403)
        form = await read_form(request)
        mid = form.get("mapping_id", "")
        op = live.save_default if save else live.revert
        changes.act_as(_peer_actor(a, form))   # (the change history's author)
        if not save and state.config.get_mapping(mid) is not None:   # (else nobody is on it)
            await person_acts(state, peer_user(_peer_actor(a, form)), [mapping_key(mid)],
                              "put the mapping back to default", client_ip(request))
        try:
            outcome = await op(state, mappings=[mid], can_buses=(), ip=client_ip(request),
                               user=_peer_actor(a, form), actor=peer_user(_peer_actor(a, form)))
        except (live.UnknownIds, ConfigError) as e:
            return _peer_json(a, {"ok": False, "error": ops.live_refusal(e)}, 400)
        done = outcome.mappings[0] if outcome.mappings else None
        return _peer_json(a, {"ok": True, "name": done.name if done else mid,
                              "change": done.change if done else None,
                              "saved": outcome.saved, "failed": list(outcome.failed)})

    async def cluster_mapping_save_default(request: Request) -> Response:
        return await _cluster_live(request, save=True)

    async def cluster_mapping_revert(request: Request) -> Response:
        return await _cluster_live(request, save=False)

    async def cluster_live_peer(request: Request) -> Response:
        """Browser-facing proxy (3.4.0): the fleet view's Save as default / Back to default
        of a peer's mapping, sent to its mapping-save-default / mapping-revert with the
        shared key. Only to a peer that says it can (caps: live-settings). From the peer's
        edit form (hx-target the form panel), the answer is empty: the form closes."""
        if deny := require_peer_access(request):
            return deny
        form = await read_form(request)
        action, mid = form.get("action", ""), form.get("mid", "")
        if action not in ("save-default", "revert"):
            return PlainTextResponse(_("Unknown action"), status_code=400)
        target = _peer_target(form.get)
        if isinstance(target, PlainTextResponse):
            return target
        payload = await state.cluster.fetch_peer(target)
        if payload is None:   # (no answer: nothing is known of what it can do)
            return PlainTextResponse(_("Peer did not accept the command "
                                       "(unreachable or rejected)."), status_code=502)
        if LIVE_CAP not in peer_caps(payload):
            return PlainTextResponse(_("This node runs a version without live and default "
                                       "settings: upgrade it."), status_code=409)
        res = await state.cluster.post_peer(target, f"/api/cluster/mapping-{action}",
                                            {"mapping_id": mid}, actor=ctx.actor(request),
                                            late=True)
        if res and res.get("unanswered"):
            return _unanswered(request, target, mid, action,
                               f"cluster_live_{action.replace('-', '_')}")
        if not res or not res.get("ok"):
            why = res.get("error") if res and res.get("ok") is False else None
            if isinstance(why, str) and why:
                return PlainTextResponse(_("The peer did not accept the command: {0}").format(
                    why[:500]), status_code=502)
            return PlainTextResponse(_("Peer did not accept the command "
                                       "(unreachable or rejected)."), status_code=502)
        state.cluster.forget(target)   # the refresh this triggers shows the change
        addr = peer_addr(target["ip"], target["port"])
        name = str(res.get("name", mid))[:200]
        state.log(f"cluster: sent {action} to {addr} for '{name}'")
        ctx.audit(request, f"cluster_live_{action.replace('-', '_')}", f"{addr}/{name}")
        change = res.get("change")
        if change is None:
            text = _("“{0}” on {1} has no live change.").format(name, addr)
        elif action == "save-default":
            text = _("“{0}” saved as default on {1}.").format(name, addr)
        else:
            text = _("“{0}” is back to default on {1}.").format(name, addr)
        failed = [str(f)[:300] for f in res.get("failed") or [] if isinstance(f, str)]
        return Response("", headers={"HX-Trigger": "refreshCluster", **notice(
            " ".join([text, *failed[:3]]), "warn" if failed else "ok")})

    def _peer_target(getter: Callable[[str, str], str]) -> dict | PlainTextResponse:
        """The peer a browser request names by host + port (as the fleet view shows them)
        — a discovered or configured one — or the error response. The address and
        scheme used, and so where the shared key goes, are that peer's own; nothing else
        in the request picks them."""
        try:
            port = int(getter("port", "0"))
        except (TypeError, ValueError):
            return PlainTextResponse(_("Bad peer port"), status_code=400)
        target = state.cluster.find_target(getter("host", ""), port)
        if target is None:
            return PlainTextResponse(_("Unknown cluster peer"), status_code=403)
        return target

    async def cluster_peer_form(request: Request) -> Response:
        """Browser-facing proxy: load a peer's mapping into the edit form (rendered
        here so the CSRF token is the browser's). Submits to /api/cluster/peer-save."""
        if deny := require_peer_access(request):
            return deny
        # A GET, so the middleware's CSRF check doesn't cover it; the Edit button (htmx)
        # sends the token header, a link from another site can't — so such a link can't
        # make this node call a peer with the key.
        if not auth.csrf_token_matches(request, request.headers.get("x-csrf-token")):
            return csrf_failed()
        target = _peer_target(request.query_params.get)
        if isinstance(target, PlainTextResponse):
            return target
        data = await state.cluster.get_peer(target, "/api/cluster/mapping-data",
                                            {"mid": request.query_params.get("mid", "")})
        if not data or not isinstance(data.get("mapping"), dict):
            return PlainTextResponse(_("Could not load the peer's mapping."), status_code=502)
        try:
            mapping = MappingConfig.from_dict(data["mapping"])
        except Exception:  # (a section of it that is not an object)
            return PlainTextResponse(_("Could not load the peer's mapping."), status_code=502)
        # its version: in the answer since 2.9.0, else what the fleet view was told
        version = data.get("version") or (await state.cluster.fetch_peer(target) or {}).get(
            "version", "")
        return await ctx.arender(request, "_mapping_form.html", **form_context(
            mapping, data.get("ports", []), data.get("ips", []), is_new=False,
            links=_peer_links(data), mqtt_stored=mapping.mqtt.password,
            **_peer_form(target, mapping, version, data["mapping"].get("id"), data)))

    async def cluster_peer_save(request: Request) -> Response:
        """Browser-facing proxy: forward an edited mapping to the peer's key-guarded save.
        Only the known mapping-form fields are relayed, validated locally first, and the
        trace file is reduced to a sanitised name (see _peer_save_fields); the mapping must
        already exist on the peer. On a peer or validation error, re-render the form."""
        if deny := require_peer_access(request):
            return deny
        form = await read_form(request)
        target = _peer_target(form.get)
        if isinstance(target, PlainTextResponse):
            return target

        # Fetch the peer's current mapping (for the stored trace value + to confirm it
        # exists — the fleet view only edits) and its version, concurrently.
        data, local = await asyncio.gather(
            state.cluster.get_peer(target, "/api/cluster/mapping-data",
                                   {"mid": form.get("id", "")}),
            state.cluster.get_peer(target, "/api/cluster/local"))

        version = (data or {}).get("version") or (local or {}).get("version", "")
        if not data and not version:   # (no answer: the version the form was made for)
            version = form.get("peer_version", "")[:40]

        def _box(name: str) -> str:
            """A "remove the stored password" box the form had ticked, for a peer that did
            not answer: there is one to remove, so the box is shown again."""
            return "1" if form.get(name) in ("on", "1") and not data else ""

        async def _reload(msg: str | None) -> Response:
            peer = data or {}
            try:
                stored = (MappingConfig.from_dict(peer["mapping"])
                          if isinstance(peer.get("mapping"), dict) else None)
            except Exception:  # (a peer's mapping this node can't read: the form as posted)
                stored = None
            ports = peer.get("ports", [])
            mapping = mapping_for_rerender(form, stored, ports)
            # (without the peer's ports the adapter is not known, nor is one behind a link
            # of its own that they don't list: the USB boxes as posted)
            unknown = _match_unknown(mapping, ports)
            ticked = [p for p in ("serial_", "serial_b_")
                      if form.get(p + "usb_match") in ("on", "1")
                      and (not data or f"{p[:-1]}.match" in unknown)]
            return await ctx.arender(
                request, "_mapping_form.html", status_code=400, usb_match_ticked=ticked,
                **form_context(
                    mapping, ports, peer.get("ips", []), is_new=False, error=msg,
                    links=_peer_links(data), form=form,
                    mqtt_stored=stored.mqtt.password if stored else _box(MQTT_PASSWORD_CLEAR),
                    tls_stored=(stored.network.tls_key_password if stored
                                else _box("network_tls_key_password_clear")),
                    mqtt_key_stored=(stored.mqtt.client_key_password if stored
                                     else _box("mqtt_client_key_password_clear")),
                    **_peer_form(target, mapping, version, form.get("id", ""), peer,
                                 posted=None if data else form)))

        if not data:
            return await _reload(_("The peer rejected the change or was unreachable."))
        # checked first, as the peer's own save does (ops.save_mapping_from_form): the form
        # shown again has the current revision, so another refusal must not hide a change
        rev = form.get("rev", "")
        if rev and isinstance(data.get("rev"), str) and data["rev"] not in ("", rev):
            return await _reload(ops._changed())
        fields, ferr = _peer_save_fields(form, data.get("mapping"), version)
        if ferr or fields is None:
            return await _reload(ferr)
        try:  # the peer's mapping as this node reads it, for the read-back after the save
            peer_mapping = MappingConfig.from_dict(data["mapping"])
        except Exception:  # (a section of it that is not an object): nothing is sent
            return await _reload(_("Could not load the peer's mapping."))
        res = await state.cluster.post_peer(target, "/api/cluster/mapping-save", fields,
                                            actor=ctx.actor(request), late=True)
        if res and res.get("unanswered"):
            what = str(data["mapping"].get("name") or form.get("id", ""))[:64]
            addr = _no_answer(target, what, "an edit")
            ctx.audit(request, "cluster_edit", f"{addr}/{what}: no answer in time")
            return await _reload(_(
                "No answer from {0} in time: it may have applied the change. Close this form "
                "and look at the mapping before you apply it again.").format(addr))
        if res and res.get("ok"):
            state.cluster.forget(target)   # the refresh this triggers shows the change
            addr = peer_addr(target["ip"], target["port"])
            name = str(res.get("name", ""))
            state.log(f"cluster: edited '{name}' on {addr}")
            ctx.audit(request, "cluster_edit", f"{addr}/{name}")
            why = res.get("start_error")   # from a 2.9+ peer
            why, raw = reason(why) if isinstance(why, str) else ("", "")
            # "Apply and save as default" (a 3.4.0+ peer): refused there, it stays live
            save_error = res.get("save_error")
            not_default = (" " + _("It was applied live, but not saved as default: {0}").format(
                save_error[:500]) if isinstance(save_error, str) and save_error else "")
            # (what that node put back to its default: it can't apply any more)
            told = res.get("replaced")
            not_default += "".join(f" {t[:300]}" for t in told[:10] if isinstance(t, str)) \
                if isinstance(told, list) else ""
            done = (_("“{0}” applied and saved as default on {1}.") if res.get("saved") is True
                    else _("“{0}” applied on {1}.")).format(name, addr)
            note = (notice(_("“{0}” applied on {1}, but it could not start: {2}").format(
                        name, addr, why) + not_default, "warn", detail=raw) if why
                    else notice(done + not_default, "warn" if not_default else "ok"))
            # read it back: what the peer didn't keep of what was sent (an older version)
            after = await state.cluster.get_peer(target, "/api/cluster/mapping-data",
                                                 {"mid": form.get("id", "")})
            lost = []
            if after and isinstance(after.get("mapping"), dict):
                ports = data.get("ports", [])
                sent = mapping_for_rerender(ImmutableMultiDict(fields), peer_mapping, ports)
                unknown = _match_unknown(sent, ports)
                lost = [p for p in not_kept(sent, after["mapping"]) if p not in unknown]
            if not lost:
                return Response("", headers={"HX-Trigger": "refreshCluster", **note})
            state.log(f"cluster: {addr} (version {version or '?'}) did not keep "
                      f"{', '.join(lost)} of '{name}'")
            text = _("Applied on {0} (version {1}), but it did not keep: {2}.").format(
                addr, version or "?", ", ".join(lost[:12]) + (" …" if len(lost) > 12 else ""))
            return HTMLResponse(f'<div class="banner warn">{escape(text)} <button type="button" '
                                f'class="btn sm" data-cancel>{escape(_("Close"))}</button></div>',
                                headers={"HX-Trigger": "refreshCluster", **note})
        return await _reload((res or {}).get("error") or _("The peer rejected the change or was "
                                                     "unreachable."))

    # ---- the update relay (ser2netweb/updates/relay.py): a node in the mode download or
    #      auto serves the release it verified to the other nodes, and nobody else
    async def cluster_update(request: Request) -> Response:
        """Peer-facing: the release this node relays - its version, update-manifest.json
        and SHA256SUMS (base64), the files a peer can fetch and what this node checked of
        it ("vouch"); "version" "" when it relays none. Key-guarded, signed for the
        request; a node that asks makes this one look at what its peers need soon."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        if state.config.updates.mode not in DOWNLOAD_MODES:
            return _peer_json(a, relay.nothing())
        offer = await asyncio.to_thread(relay.offer, state.data_dir)
        state.updates.relay_asked()
        return _peer_json(a, offer)

    async def cluster_update_file(request: Request) -> Response:
        """Peer-facing: one file of the release this node relays, streamed; only of the
        version it relays and a name its manifest lists, else 404. Key-guarded; the file
        is not signed: the peer checks its size and SHA-256 against the manifest."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        version = str(request.path_params.get("version", ""))
        name = str(request.path_params.get("name", ""))
        opened = await asyncio.to_thread(relay.open_file, state.data_dir, version, name) \
            if state.config.updates.mode in DOWNLOAD_MODES else None
        if opened is None:
            return _peer_json(a, {"error": "not_found"}, 404)
        fh, size = opened
        state.log(f"updates: relay: sending {name} of ser2netweb {version} to the cluster "
                  f"node at {client_ip(request)}")
        return StreamingResponse(relay.chunks(fh, size), media_type="application/octet-stream",
                                 headers={"Content-Length": str(size), AUTH_HEADER: AUTH_SCHEME})

    # ---- a fleet rollout (ser2netweb/updates/rollout.py): this node's admin has a release
    #      installed on other nodes; each node installs only what it verified itself
    async def cluster_update_install(request: Request) -> Response:
        """Peer-facing: a fleet rollout's request to install `version` here, from the node
        that coordinates it. Signed requests only (the raw key of a node running 2.8.0 or
        older is refused: it says nothing about who sent it); this node decides by its own
        rules (UpdateChecker.peer_install: updates.allow_peer_install, the release its own
        check offers and verified, an installation that restarts by itself). 200 {"ok":
        true, "at": this node's time} once the installation has started, 400 {"ok": false,
        "error": a refusal's code, "detail"} (post_peer passes a 400 on); signed."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        if a is None or a.legacy:
            return _peer_json(a, {"error": "forbidden", "reason": "signed-only"}, 403)
        form = await read_form(request)
        version, rid = form.get("version", "").strip(), form.get("rollout", "")
        force = form.get("force", "0")
        if not _RELEASE.fullmatch(version) or not _ROLLOUT_ID.fullmatch(rid) \
                or force not in ("0", "1"):
            return _peer_json(a, {"ok": False, "error": "invalid",
                                  "detail": "version (X.Y.Z), rollout (16 hex digits) and "
                                            "force (0 or 1) are needed"}, 400)
        user = _CONTROL.sub("", str(form.get(ACTOR_FIELD) or "")).strip()[:ACTOR_MAX]
        node = re.sub(r"[\s/]+", "", str(form.get(ACTOR_NODE_FIELD) or ""))[:64]
        try:
            st = await state.updates.peer_install(
                version, actor=user or "?", node=node or a.sender[:16] or "?", rollout=rid,
                force=force == "1", ip=client_ip(request))
        except InstallRefused as e:
            return _peer_json(a, {"ok": False, "error": e.code, "detail": str(e)[:500],
                                  **({"busy": e.busy} if e.busy else {})}, 400)
        inst = st.get("install") if isinstance(st, dict) else None
        now_state = (inst if isinstance(inst, dict) else st if isinstance(st, dict)
                     else {}).get("state", "")
        return _peer_json(a, {"ok": True, "at": time.time(), "state": now_state})

    async def _peer_update_call(request: Request, approve: bool) -> Response:
        """Peer-facing (3.5.0): another node's Fleet updates page asks this node to check
        now, or approves the release offered for its maintenance window. Signed requests
        only; done only while updates.allow_peer_install is on (UpdateChecker.peer_check /
        peer_approve), audited here with who asked. 200 {"ok": true, ...}, 400 {"ok":
        false, "error": a refusal's code, "detail"} (post_peer passes a 400 on); signed."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        if a is None or a.legacy:
            return _peer_json(a, {"error": "forbidden", "reason": "signed-only"}, 403)
        form = await read_form(request)
        user = _CONTROL.sub("", str(form.get(ACTOR_FIELD) or "")).strip()[:ACTOR_MAX]
        node = re.sub(r"[\s/]+", "", str(form.get(ACTOR_NODE_FIELD) or ""))[:64]
        who = {"actor": user or "?", "node": node or a.sender[:16] or "?",
               "ip": client_ip(request)}
        try:
            if approve:
                version = form.get("version", "").strip()
                if not _RELEASE.fullmatch(version) or form.get("approve", "1") not in ("0", "1"):
                    return _peer_json(a, {"ok": False, "error": "invalid",
                                          "detail": "version (X.Y.Z) and approve (0 or 1) "
                                                    "are needed"}, 400)
                out = await state.updates.peer_approve(
                    version, approve=form.get("approve", "1") == "1", **who)
            else:
                out = await state.updates.peer_check(**who)
        except InstallRefused as e:
            return _peer_json(a, {"ok": False, "error": e.code, "detail": str(e)[:500]}, 400)
        except RuntimeError as e:   # (check_now while the mode is off)
            return _peer_json(a, {"ok": False, "error": "off", "detail": str(e)[:500]}, 400)
        return _peer_json(a, {"ok": True, **out})

    async def cluster_update_check(request: Request) -> Response:
        return await _peer_update_call(request, approve=False)

    async def cluster_update_approve(request: Request) -> Response:
        return await _peer_update_call(request, approve=True)

    async def cluster_history(request: Request) -> Response:
        """Peer-facing (3.6.0): another cluster node reads this node's traffic history for
        its user (routes/history_nodes.py: the user and their role travel with the
        request, this node's role rules apply). Signed requests only - never the raw key,
        whose sender nothing vouches for."""
        a, deny = await _peer_auth(request)
        if deny:
            return deny
        if a is None or a.legacy:
            return _peer_json(a, {"error": "forbidden", "reason": "legacy"}, 403)
        from . import history_nodes

        form = await read_form(request)
        return await history_nodes.peer_answer(state, request, a, form,
                                               _peer_actor(a, form), _peer_json)

    def _rollout_denied(request: Request) -> Response | None:
        """The rollout's browser routes: a signed-in admin (they act on other nodes)."""
        if deny := ctx.require_role(request, "admin"):
            return deny
        if is_anonymous(request):
            return PlainTextResponse(_("Sign in to manage other cluster nodes."), status_code=403)
        return None

    def _rollout_panel(request: Request, headers: dict[str, str] | None = None) -> Response:
        r = state.rollout.status()
        running = r.get("state") in _rollout.ACTIVE
        return render(request, "_rollout.html", headers=headers,
                      r=r if r.get("state") != "none" else None, running=running,
                      counts=_rollout.counts(r))

    async def _rollout_form_page(request: Request, version: str, *, error: str = "",
                                 picked: ImmutableMultiDict[str, str] | None = None,
                                 status_code: int = 200) -> Response:
        nodes = await state.rollout.survey(fresh=True)
        versions = _rollout.candidates(nodes)
        if version not in versions:
            version = _rollout.default_version(nodes)
        rows = []
        for n in nodes:
            code = _rollout.why_not(n, version) if version else "current"
            rows.append({"id": n["id"], "name": n["name"], "addr": n["addr"],
                         "self": n["self"], "version": n["version"], "code": code,
                         "why": why_not_text(code) if code else "",
                         "dom": domid(n["id"] or n["addr"])})
        chosen = set(picked.getlist("node")) if picked is not None else {
            r["id"] for r in rows if not r["code"]}
        able = [r for r in rows if not r["code"] and r["id"] in chosen and not r["self"]]
        canary = picked.get("canary", "") if picked is not None else ""
        if canary not in chosen:
            canary = able[0]["id"] if able else ""
        batch = (picked.get("batch") if picked is not None else "") or "1"
        return render(request, "_rollout_form.html", status_code=status_code,
                      versions=versions, version=version, rows=rows, chosen=chosen,
                      canary=canary, batch=batch, batch_max=_rollout.BATCH_MAX,
                      force=picked is not None and picked.get("force") in ("1", "on"),
                      error=error)

    async def cluster_rollout(request: Request) -> Response:
        """Browser: the rollout's progress panel (the last one when none runs)."""
        if deny := _rollout_denied(request):
            return deny
        # (a GET: htmx sends the token header, a link from another site can't)
        if not auth.csrf_token_matches(request, request.headers.get("x-csrf-token")):
            return csrf_failed()
        return _rollout_panel(request)

    async def cluster_rollout_form(request: Request) -> Response:
        """Browser: "Update nodes…": the version, each node with a tick box or why it
        can't, the canary, the batch, force. Asks every peer for its state now (and so
        only with the token header, as the peer form)."""
        if deny := _rollout_denied(request):
            return deny
        if not auth.csrf_token_matches(request, request.headers.get("x-csrf-token")):
            return csrf_failed()
        if state.rollout.running():
            return _rollout_panel(request)
        return await _rollout_form_page(request, request.query_params.get("version", ""))

    async def cluster_rollout_start(request: Request) -> Response:
        """Browser: start the rollout the form describes; its progress panel, or the form
        again with why not (400)."""
        if deny := _rollout_denied(request):
            return deny
        form = await read_form(request)
        version = form.get("version", "").strip()
        try:
            batch = int(form.get("batch", "1"))
        except ValueError:
            batch = 0
        if not 1 <= batch <= _rollout.BATCH_MAX:
            return await _rollout_form_page(
                request, version, picked=form, status_code=400,
                error=_("Nodes at a time: 1 to {0}.").format(_rollout.BATCH_MAX))
        nodes = form.getlist("node")
        if too_many := too_many_nodes_text(nodes):
            return await _rollout_form_page(request, version, picked=form, status_code=400,
                                            error=too_many)
        # (the "First" button of a node that was unticked stays on: then the first one chosen)
        canary = form.get("canary", "")
        try:
            await state.rollout.start(version, nodes,
                                      canary=canary if canary in nodes else None, batch=batch,
                                      force=form.get("force") in ("1", "on"),
                                      by=ctx.actor(request), ip=client_ip(request))
        except RolloutRefused as e:
            return await _rollout_form_page(request, version, picked=form, status_code=400,
                                            error=rollout_refusal_text(e, version))
        return _rollout_panel(request, headers={"HX-Trigger": "refreshCluster"})

    async def cluster_rollout_stop(request: Request) -> Response:
        """Browser: stop the rollout (the nodes asked already are waited for)."""
        if deny := _rollout_denied(request):
            return deny
        await state.rollout.stop(ctx.actor(request), client_ip(request))
        return _rollout_panel(request, headers={"HX-Trigger": "refreshCluster"})

    return [
        Route("/api/cluster/status", cluster_status),
        Route("/api/cluster/local", cluster_local, max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/control", cluster_control, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/control-peer", cluster_control_peer, methods=["POST"]),
        Route("/api/cluster/mapping-data", cluster_mapping_data, max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/mapping-save", cluster_mapping_save, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/mapping-save-default", cluster_mapping_save_default,
              methods=["POST"], max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/mapping-revert", cluster_mapping_revert, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/peer-form", cluster_peer_form),
        Route("/api/cluster/peer-save", cluster_peer_save, methods=["POST"]),
        Route("/api/cluster/live-peer", cluster_live_peer, methods=["POST"]),
        Route(relay.OFFER_PATH, cluster_update, max_body_size=PEER_MAX_BODY),
        Route(relay.FILE_PATH + "/{version}/{name}", cluster_update_file,
              max_body_size=PEER_MAX_BODY),
        Route(_rollout.PEER_PATH, cluster_update_install, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route(_fleet.CHECK_PATH, cluster_update_check, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/history", cluster_history, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route(_fleet.APPROVE_PATH, cluster_update_approve, methods=["POST"],
              max_body_size=PEER_MAX_BODY),
        Route("/api/cluster/rollout", cluster_rollout),
        Route("/api/cluster/rollout-form", cluster_rollout_form),
        Route("/api/cluster/rollout", cluster_rollout_start, methods=["POST"]),
        Route("/api/cluster/rollout/stop", cluster_rollout_stop, methods=["POST"]),
    ]
