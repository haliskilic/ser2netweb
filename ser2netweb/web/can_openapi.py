"""The CAN part of the REST API's OpenAPI description (api.openapi_spec): the paths of
routes/can.py's calls under /can and their schemas, the bus's made from its config
dataclasses (ser2netweb/can/config.py) as the mapping's are."""
from __future__ import annotations

from typing import Any, Callable

from ..can import config as can_config
from ..can import stream
from ..can.backend import BusSettings

# the config classes a CAN bus is made of, by their schema name in the spec
CAN_CLASSES: dict[str, type] = {
    "CanBus": can_config.CanBusConfig, "CanAdapter": can_config.CanAdapter,
    "CanMatch": can_config.CanMatch, "PythonCanSettings": can_config.PythonCanSettings,
    "CanBusSettings": can_config.CanBusSection, "CanTxPolicy": can_config.CanTxPolicy,
    "CanPeriodicJob": can_config.PeriodicJob, "CanServices": can_config.CanServices,
    "CanService": can_config.CanService, "CanLend": can_config.CanLend,
    "CanRecord": can_config.CanRecord,
    "CanLocks": can_config.CanLocks, "BusSettings": BusSettings,
    "CanSignals": can_config.CanSignalsConfig, "CanE2eRule": can_config.E2eRule,
    "CanAlerts": can_config.CanAlerts, "CanAlertRule": can_config.AlertRule,
    "CanMqtt": can_config.CanMqtt,
}
ENUMS = {("CanAdapter", "backend"): can_config.BACKENDS,
         ("E2eRule", "method"): can_config.CHECKSUM_METHODS,
         ("AlertRule", "kind"): can_config.ALERT_KINDS,
         ("AlertRule", "op"): can_config.SIGNAL_OPS,
         ("CanMqtt", "frames"): can_config.MQTT_FRAMES,
         ("CanMqtt", "payload_format"): can_config.MQTT_PAYLOADS,
         ("CanMqtt", "value_format"): can_config.MQTT_VALUES}
NOTES = {
    ("CanBusConfig", "enabled"): "Run the bus. Left out of a POST or PUT: true.",
    ("CanBusSection", "listen_only"): "true: the adapter never acknowledges a frame and "
                                      "never sends (the default); false: it takes part in "
                                      "the bus.",
    ("CanBusSection", "manage"): "false: ser2netweb never changes the adapter's settings, "
                                 "it only reports them.",
    ("CanTxPolicy", "enabled"): "Transmission at all (off by default).",
    ("CanTxPolicy", "allow_ids"): "The identifiers that may be sent: hex ids and ranges, "
                                  "x for 29-bit (100-1FF, 7DF, 18DA0000x-18DAFFFFx); empty "
                                  "= any.",
    ("CanTxPolicy", "operators_may_configure"): "Operators may change the bit timing and "
                                                "modes live (PUT .../settings).",
    ("CanTxPolicy", "periodic"): "The bus's periodic list (POST / DELETE .../periodic "
                                 "change it).",
    ("PeriodicJob", "can_id"): "\"123\", or \"18DAF110x\" for a 29-bit identifier.",
    ("PeriodicJob", "data"): "The payload in hex.",
    ("CanSignalsConfig", "databases"): "The database files attached, in order (files in "
                                       "the bus's folder).",
    ("CanSignalsConfig", "simulate"): "The nodes the rest-bus simulation plays by default.",
    ("CanSignalsConfig", "start_values"): "\"Message.Signal\": a number or a value's name "
                                          "(else the database's start value, else 0).",
    ("CanSignalsConfig", "autostart"): "The rest-bus simulation of `simulate` starts with "
                                       "the bus while it may transmit.",
    ("CanMqtt", "password"): "Never shown: ******** when set. In a PUT or PATCH, blank or "
                             "******** keeps the stored password; null removes it.",
    ("CanMqtt", "client_key_password"): "As password: never shown; blank or ******** keeps "
                                        "it, null removes it.",
    ("CanMqtt", "commands"): "<base>/send (and Sparkplug B DCMD) send frames through the "
                             "transmit policy.",
}

_FRAME = {"type": "object", "properties": {
    "seq": {"type": "integer", "description": "one per frame and bus, from 1"},
    "ts": {"type": "string", "description": "ns since the epoch (as text): received, or "
                                            "for an echo when its transmission completed"},
    "hw": {"type": "string", "description": "ns on the adapter's clock (as text; 0: none)"},
    "id": {"type": "string", "description": "\"123\" (11-bit), \"18DAF110x\" (29-bit)"},
    "rtr": {"type": "boolean"}, "fd": {"type": "boolean"}, "brs": {"type": "boolean"},
    "esi": {"type": "boolean"},
    "err": {"type": "boolean", "description": "an error frame (linux/can/error.h)"},
    "tx": {"type": "boolean", "description": "an echo of a frame sent through this adapter"},
    "origin": {"type": "integer", "description": "0 from the bus, the session id of the "
                                                 "sender for an echo, -1 another program "
                                                 "of the server's computer"},
    "len": {"type": "integer"}, "data": {"type": "string", "description": "hex"},
    "classes": {"type": "array", "items": {"type": "string"},
                "description": "an error frame's classes"}}}
_OUTGOING = {"type": "object", "required": ["id"], "properties": {
    "id": {"type": "string", "description": "\"123\", or \"18DAF110x\" for 29 bits"},
    "data": {"type": "string", "description": "hex; none for a remote request",
             "default": ""},
    "len": {"type": "integer", "description": "a remote request's DLC (else the data's "
                                              "length)"},
    "rtr": {"type": "boolean", "default": False}, "fd": {"type": "boolean", "default": False},
    "brs": {"type": "boolean", "default": False},
    "ref": {"type": "integer", "description": "your own number, given back in its result"},
    "gap_us": {"type": "integer", "default": 0,
               "description": "not before this long after the previous frame of the call"},
    "max_age_ms": {"type": "integer", "default": 0,
                   "description": "given up when not sent within this long (0: the bus's "
                                  "tx.max_age_ms)"}}}
_OPEN = {"type": "object", "additionalProperties": True}


def schemas(field_schema: Callable[[type, Any, Any], dict]) -> dict[str, Any]:
    """The CAN schemas; `field_schema`: api._field_schema (one dataclass field)."""
    import dataclasses
    import typing

    out: dict[str, Any] = {}
    for name, cls in CAN_CLASSES.items():
        hints = typing.get_type_hints(cls)
        props = {f.name: field_schema(cls, f, hints[f.name]) for f in dataclasses.fields(cls)
                 if not (cls is can_config.CanBusConfig and f.name in ("id", "input_notes"))}
        if cls is can_config.CanBusConfig:
            props["id"] = {"type": "string", "readOnly": True,
                           "description": "Assigned by the server; ignored in a request body."}
            props["status"] = {"allOf": [{"$ref": "#/components/schemas/CanBusStatus"}],
                               "readOnly": True}
            props["warnings"] = {"type": "array", "items": {"type": "string"},
                                 "readOnly": True, "description": "In the answer to a "
                                 "create / update, when there are any."}
        out[name] = {"type": "object", "properties": props, "additionalProperties": True}
    out["CanBus"]["description"] = (
        "A CAN bus: its adapter, bit timing and modes, transmit policy, network services, "
        "ring buffer and locks. Every field left out gets the default shown (PUT replaces "
        "the whole bus; PATCH changes only what it names). A change of adapter, bus or "
        "record starts its engine afresh (its clients are closed); the rest applies live.")
    out["BusSettings"]["description"] = (
        "The adapter's bit timing and modes: a number that is 0 is the adapter's choice.")
    out.update({
        "CanBusStatus": {**_OPEN, "description": "The bus's live state (CAN_SPEC 4.6): "
                         "id, name, state (stopped, starting, running, adapter-missing, "
                         "error), error, adapter, link (state, tec, rec, ...), settings "
                         "(wanted, actual, differs), rates, totals, tx, sessions, locks, "
                         "periodic, ring (frames, first_seq, last_seq), since."},
        "CanBusList": {"type": "object", "properties": {
            "buses": {"type": "array", "items": {"$ref": "#/components/schemas/CanBus"}}}},
        "CanAdapters": {"type": "object", "properties": {"adapters": {
            "type": "array", "items": {"type": "object", "additionalProperties": True,
                                       "properties": {
                                           "backend": {"type": "string"},
                                           "channel": {"type": "string"},
                                           "name": {"type": "string"},
                                           "hardware": {"type": "string"},
                                           "caps": {"type": "array",
                                                    "items": {"type": "string"}},
                                           "available": {"type": "boolean"},
                                           "used_by": {"type": "array",
                                                       "items": {"type": "string"}}}}}}},
        "CanFrame": _FRAME,
        "CanFrames": {"type": "object", "properties": {
            "id": {"type": "string"},
            "frames": {"type": "array", "items": {"$ref": "#/components/schemas/CanFrame"}},
            "first_seq": {"type": "integer"}, "last_seq": {"type": "integer"},
            "missed": {"type": "integer", "description": "frames after `after` the ring no "
                                                         "longer has"},
            "next": {"type": "integer", "description": "the `after` to ask for next"}}},
        "CanIds": {"type": "object", "properties": {
            "id": {"type": "string"}, "ids": {"type": "array", "items": _OPEN,
                                              "description": "one row per identifier: "
                                              "count, last data, periods"}}},
        "CanOutgoing": _OUTGOING,
        "CanSendBody": {"oneOf": [{"$ref": "#/components/schemas/CanOutgoing"},
                                  {"type": "array", "maxItems": stream.MAX_BATCH,
                                   "items": {"$ref": "#/components/schemas/CanOutgoing"}}]},
        "CanSendResult": {"type": "object", "properties": {
            "id": {"type": "string"},
            "results": {"type": "array", "items": {"type": "object", "properties": {
                "ref": {"type": "integer"},
                "result": {"type": "string", "description": "sent, queued (not out within "
                           "the second waited), expired, flushed, failed, or a refusal: "
                           "stopped, listen-only, tx-disabled, not-allowed, locked, "
                           "id-not-allowed, fd-on-classic-bus, bad-frame, bad-length, "
                           "rate-limit, queue-full"},
                "seq": {"type": "integer"}, "ts": {"type": "string"},
                "hw": {"type": "string"}, "error": {"type": "string"}}}},
            "summary": {"type": "object", "additionalProperties": {"type": "integer"}}}},
        "CanPeriodicList": {"type": "object", "properties": {
            "id": {"type": "string"},
            "periodic": {"type": "array", "items": _OPEN,
                         "description": "the stored list, each with running, sent, "
                                        "skipped, failed, measured_period_ms"},
            "session_jobs": {"type": "array", "items": _OPEN,
                             "description": "periodic frames of stream clients"},
            "job": {"$ref": "#/components/schemas/CanPeriodicJob"},
            "deleted": {"type": "string"},
            "warnings": {"type": "array", "items": {"type": "string"}}}},
        "CanLockBody": {"type": "object", "properties": {
            "kinds": {"type": "array", "items": {"type": "string", "enum": ["tx", "config"]},
                      "default": ["tx"]},
            "minutes": {"type": "number", "description": "how long (or seconds); 10 "
                                                         "minutes when neither"},
            "seconds": {"type": "number"},
            "note": {"type": "string"},
            "force": {"type": "boolean", "default": False,
                      "description": "an admin breaks another user's lock"}}},
        "CanLocks": {"type": "object", "properties": {
            "id": {"type": "string"},
            "lock": {"type": "object", "properties": {
                "kinds": {"type": "array", "items": {"type": "string"}},
                "user": {"type": "string"},
                "until": {"type": "number", "description": "Unix time"},
                "note": {"type": "string"}, "since": {"type": "number"}}},
            "released": {"type": "array", "items": {"type": "string"}},
            "locks": {"type": "array", "items": _OPEN}}},
        "CanAction": {**_OPEN, "properties": {
            "id": {"type": "string"},
            "action": {"type": "string"},
            "changed": {"type": "boolean"},
            "status": {"$ref": "#/components/schemas/CanBusStatus"},
            "warning": {"type": "string"},
            "ok": {"type": "boolean"},
            "flushed": {"type": "integer"},
            "settings": _OPEN}},
        "CanDeleted": {"type": "object", "properties": {"deleted": {"type": "string"}}},
    })
    return out


def paths(op: Callable[..., dict], body: Callable[[str], dict]) -> dict[str, Any]:
    """The CAN paths (relative to /api/v1); `op`: api.openapi_spec's operation maker,
    `body(schema)`: a JSON request body of that schema."""
    bid = {"name": "bid", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "the bus's id"}
    lifecycle = ("start: switch the bus on (saved as enabled) and start it; stop: stop it "
                 "and switch it off; restart: start its engine afresh (its clients are "
                 "closed). `changed`: false when it was so already.")
    return {
        "/can/adapters": {"get": op(
            "CAN adapters a bus can use", ("200", "CanAdapters", "adapters"),
            description="The CAN interfaces of the server (Linux), what python-can finds, "
                        "and the simulated bus; `used_by`: the buses that use one.")},
        "/can/buses": {
            "get": op("List CAN buses (config + status)", ("200", "CanBusList", "buses"),
                      description="The live stream of a bus is a WebSocket at "
                                  "/can/buses/{bid}/stream (subprotocol "
                                  f"{stream.SUBPROTOCOL}, the native protocol of "
                                  "ser2netweb/can/stream.py), with the same bearer token."),
            "post": op("Create a CAN bus (admin token)", ("201", "CanBus", "created "
                                                         "(Location: its URL)"),
                       "BadRequest", "TooLarge", "SaveFailed", write=True,
                       body=body("CanBus"), description="Fields left out get their "
                       "defaults; the server assigns the id. Admin tokens only (403)."),
        },
        "/can/buses/{bid}": {
            "parameters": [bid],
            "get": op("Get a CAN bus", ("200", "CanBus", "the bus"), "NotFound"),
            "put": op("Replace a CAN bus (admin token)", ("200", "CanBus", "updated"),
                      "BadRequest", "NotFound", "TooLarge", "SaveFailed", write=True,
                      body=body("CanBus")),
            "patch": op("Change some fields of a CAN bus (JSON merge patch, admin token)",
                        ("200", "CanBus", "updated"), "BadRequest", "NotFound", "TooLarge",
                        "SaveFailed", write=True, body=body("MergePatch")),
            "delete": op("Delete a CAN bus (admin token)", ("200", "CanDeleted", "deleted"),
                         "NotFound", "SaveFailed", write=True),
        },
        **{f"/can/buses/{{bid}}/{action}": {
            "parameters": [bid],
            "post": op(f"{action.capitalize()} a CAN bus", ("200", "CanAction", "done"),
                       "BadRequest", "NotFound", "Conflict", "SaveFailed", write=True,
                       description=lifecycle)} for action in ("start", "stop", "restart")},
        "/can/buses/{bid}/status": {"parameters": [bid], "get": op(
            "A CAN bus's live status", ("200", "CanBusStatus", "status"), "NotFound")},
        "/can/buses/{bid}/ids": {"parameters": [bid], "get": op(
            "The identifiers seen on a CAN bus", ("200", "CanIds", "one row per id"),
            "NotFound")},
        "/can/buses/{bid}/frames": {"parameters": [bid], "get": op(
            "Frames of the ring buffer", ("200", "CanFrames", "frames after `after`"),
            "BadRequest", "NotFound", parameters=[
                {"name": "after", "in": "query", "schema": {"type": "integer", "default": 0},
                 "description": "a sequence number: the frames after it"},
                {"name": "limit", "in": "query", "schema": {"type": "integer",
                                                            "default": 1000,
                                                            "maximum": 10000}}])},
        "/can/buses/{bid}/send": {"parameters": [bid], "post": op(
            "Send frames", ("200", "CanSendResult", "the result of each frame"),
            "BadRequest", "NotFound", "Conflict", "TooLarge", write=True,
            body=body("CanSendBody"),
            description="One frame or a list (or {\"frames\": [...]}). Waits up to a "
                        "second for the frames' echoes: each result is sent (with seq, ts, "
                        "hw of its echo), a refusal code, expired, failed, or queued (not "
                        "out yet).")},
        "/can/buses/{bid}/periodic": {
            "parameters": [bid],
            "get": op("The periodic list", ("200", "CanPeriodicList", "periodic frames"),
                      "NotFound"),
            "post": op("Add a periodic frame", ("201", "CanPeriodicList", "added (job)"),
                       "BadRequest", "NotFound", "Conflict", "TooLarge", "SaveFailed",
                       write=True, body=body("CanPeriodicJob"),
                       description="Saved in the bus's tx.periodic; sent while "
                                   "transmission is allowed."),
        },
        "/can/buses/{bid}/periodic/{job}": {
            "parameters": [bid, {"name": "job", "in": "path", "required": True,
                                 "schema": {"type": "string"}}],
            "delete": op("Remove a periodic frame", ("200", "CanPeriodicList", "removed"),
                         "NotFound", "SaveFailed", write=True,
                         description="A frame of the stored list; an admin token also "
                                     "ends a stream client's periodic frame."),
        },
        "/can/buses/{bid}/settings": {"parameters": [bid], "put": op(
            "Change the adapter's bit timing and modes now", ("200", "CanAction",
                                                              "settings: wanted, actual, "
                                                              "differs, ok, warning"),
            "BadRequest", "NotFound", "Conflict", "TooLarge", write=True,
            body=body("BusSettings"),
            description="Fields left out stay as wanted now. Applied at once, not saved "
                        "(PUT /can/buses/{bid} changes the stored ones). Admin tokens; "
                        "operator tokens where the bus has tx.operators_may_configure and "
                        "nobody else holds its settings lock. An adapter that can't be "
                        "changed from here answers ok: false with the warning.")},
        "/can/buses/{bid}/flush": {"parameters": [bid], "post": op(
            "Drop what is not on the wire yet", ("200", "CanAction", "flushed"),
            "NotFound", "Conflict", write=True)},
        "/can/buses/{bid}/busrestart": {"parameters": [bid], "post": op(
            "Leave bus-off now", ("200", "CanAction", "restarted"), "NotFound", "Conflict",
            write=True)},
        "/can/buses/{bid}/lock": {
            "parameters": [bid],
            "post": op("Take the transmit and/or settings lock", ("200", "CanLocks",
                                                                   "taken"),
                       "BadRequest", "NotFound", "Conflict", "TooLarge", write=True,
                       body=body("CanLockBody")),
            "delete": op("Release locks", ("200", "CanLocks", "released"), "NotFound",
                         "Conflict", write=True, parameters=[
                             {"name": "kinds", "in": "query",
                              "schema": {"type": "string", "default": "tx,config"}},
                             {"name": "force", "in": "query",
                              "schema": {"type": "boolean", "default": False},
                              "description": "an admin token: anybody's"}]),
        },
    }

