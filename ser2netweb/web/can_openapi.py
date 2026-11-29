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
    ("CanSignalsConfig", "databases"): "The database files attached, in order (PUT / "
                                       "DELETE .../databases/{name} store and remove them).",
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
            "seconds": {"type": "integer"},
            "settings": _OPEN}},
        "CanDeleted": {"type": "object", "properties": {"deleted": {"type": "string"}}},
    })
    out.update(tool_schemas())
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
        "/can/buses/{bid}/pcap": {"parameters": [bid], "get": _pcap(op(
            "A live pcapng stream of a CAN bus", ("200", "CanAction", "pcapng"),
            "NotFound", "Conflict",
            description="The bus's frames from now on (both directions, error frames too) "
                        "as pcapng with LINKTYPE_CAN_SOCKETCAN, until the bus stops or the "
                        "client goes: `curl -sN -H \"Authorization: Bearer TOKEN\" URL | "
                        "wireshark -k -i -`. Read only; any token. 409 when the bus is not "
                        "running, or too many streams are open (reason busy)."))},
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
        "/can/buses/{bid}/identify": {"parameters": [bid], "post": op(
            "Blink the adapter's LED", ("200", "CanAction", "blinking (seconds)"),
            "BadRequest", "NotFound", "Conflict", write=True,
            body={"required": False, "content": {"application/json": {"schema": {
                "type": "object", "properties": {"seconds": {
                    "type": "integer", "minimum": 1, "maximum": 60, "default": 5}}}}}},
            description="To find the adapter among others: adapters whose status has "
                        "\"identify\" in adapter.caps (a Kvaser: on Linux through the "
                        "ser2netweb helper, ethtool --identify; with python-can through "
                        "CANlib). Operator and admin tokens; audited. 409 with reason "
                        "not-supported, not-permitted (no helper) or failed.")},
        **tool_paths(op, body, bid),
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


def _pcap(operation: dict[str, Any]) -> dict[str, Any]:
    """`operation` with a pcapng body as its 200 answer."""
    operation["responses"]["200"] = {
        "description": "a pcapng stream that goes on while the bus runs",
        "content": {"application/x-pcapng": {"schema": {"type": "string",
                                                        "format": "binary"}}}}
    return operation


def tool_paths(op: Callable[..., dict], body: Callable[[str], dict],
               bid: dict[str, Any]) -> dict[str, Any]:
    """The tools' paths (routes/can_tools.py): diagnosis, health report, bit-timing
    calculator, jobs, databases, signals, rest-bus simulation."""
    job = {"name": "job", "in": "path", "required": True, "schema": {"type": "string"}}
    name = {"name": "name", "in": "path", "required": True, "schema": {"type": "string"},
            "description": "a file name: letters, digits, '._ -'; .dbc, .arxml, .xml, .kcd "
                           "or .sym"}

    def q(key: str, kind: str = "string", text: str = "", **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"name": key, "in": "query", "schema": {"type": kind, **extra}}
        if text:
            out["description"] = text
        return out

    timing = [q("controller", text="kvaser-kcan, kvaser-rt, kvaser-flexc, bxcan, fdcan, "
                                   "flexcan, flexcan-fd, mcp2515, sja1000, twai, twai-v2; "
                                   "adapter (with bus): the limits a bus's adapter reports"),
              q("clock", "integer", "Hz (0: the controller's usual one)"),
              q("bus", text="a bus's id (controller=adapter)")]
    raw_file = {"required": True, "content": {"application/octet-stream": {
        "schema": {"type": "string", "format": "binary"}}}}
    restbus = "CanRestbus"
    return {
        "/can/health": {"get": op(
            "This computer's CAN side", ("200", "CanHealth", "the health report"),
            parameters=[q("refresh", "boolean", "make it again now")],
            description="Kernel and CAN modules, blacklists, USB adapters and their "
                        "drivers, CAN sockets, the helper; with findings.")},
        "/can/bittiming": {"get": op(
            "Bit-timing calculator", ("200", "CanBitTiming", "the settings"), "BadRequest",
            "NotFound", "Conflict", parameters=[
                *timing, q("bitrate", "number"), q("sample_point", "number", "0.5-0.95"),
                q("sjw", "integer"), q("data_bitrate", "number", "CAN FD data phase"),
                q("data_sample_point", "number"), q("max_error", "number", "default 0.005"),
                q("limit", "integer", "rows at most")],
            description="Every valid setting of a controller for a bit rate, best first, "
                        "with registers, what Linux picks, and the CAN FD data phase. "
                        "Needs no bus.")},
        "/can/bittiming/controllers": {"get": op(
            "The controllers the calculator knows", ("200", "CanControllers", "controllers"),
            parameters=[q("bus", text="also the limits this bus's adapter reports")])},
        "/can/bittiming/registers": {"get": op(
            "Register values to bit rate", ("200", "CanBitTiming", "the setting"),
            "BadRequest", "NotFound", "Conflict", parameters=[
                *timing, q("data", "boolean", "the CAN FD data phase's registers")],
            description="Any other query parameter is a register (BTR=0x001E0003, "
                        "CNF1/CNF2/CNF3, NBTP, ...) or brp, tseg1, tseg2, sjw.")},
        "/can/frames-from-log": {"post": op(
            "Frames of a CAN log file", ("200", "CanLogFrames", "the frames"), "BadRequest",
            "TooLarge", write=True, body=raw_file,
            parameters=[q("name", text="the file's name (its extension tells the format)"),
                        q("timing", "boolean", "with the times after the first frame")],
            description="candump, ASC, CSV, TRC, pcapng, pcap, BLF: the frames as the "
                        "expected frames of an expect job (error frames left out).")},
        "/can/buses/{bid}/diagnosis": {"parameters": [bid], "get": op(
            "What is most likely wrong on a CAN bus", ("200", "CanDiagnosis", "findings"),
            "NotFound", description="Findings worst first, each with title, explanation, "
                                    "evidence and suggestions; the health report's at the "
                                    "end.")},
        "/can/buses/{bid}/jobs": {
            "parameters": [bid],
            "get": op("The jobs of a bus", ("200", "CanJobs", "jobs and kinds"), "NotFound"),
            "post": op("Start a job", ("201", "CanJob", "started"), "BadRequest", "NotFound",
                       "Conflict", "TooLarge", write=True, body=body("CanJobStart"),
                       description="Driver test tools (canfdtest, sequence, id-sweep, "
                                   "generator, timing-matrix, latency, expect, responder) "
                                   "and the bit-rate scan, as the token's user: through "
                                   "the bus's transmit policy and locks. 409 with reason: "
                                   "busy, locked, stopped, listen-only, tx-disabled, ..."),
        },
        "/can/buses/{bid}/jobs/{job}": {
            "parameters": [bid, job],
            "get": op("A job's progress and result", ("200", "CanJob", "the job"),
                      "NotFound"),
            "delete": op("Cancel a job", ("200", "CanJob", "cancelled"), "NotFound",
                         write=True, description="One's own; an admin token any."),
        },
        "/can/buses/{bid}/jobs/{job}/result": {"parameters": [bid, job], "get": op(
            "A job's result as a file", ("200", "CanJob", "JSON, or CSV with format=csv"),
            "BadRequest", "NotFound", parameters=[q("format", enum=["json", "csv"])])},
        "/can/buses/{bid}/databases": {"parameters": [bid], "get": op(
            "The database files of a bus", ("200", "CanDatabases", "files"), "NotFound")},
        "/can/buses/{bid}/databases/{name}": {
            "parameters": [bid, name],
            "put": op("Store a database file (admin token)", ("201", "CanDatabases",
                                                              "stored (200: replaced)"),
                      "BadRequest", "NotFound", "TooLarge", "SaveFailed", write=True,
                      body=raw_file, parameters=[q("attach", "boolean", "default true")],
                      description="Parsed first in a separate process (a file that is no "
                                  "database is refused, nothing written); up to 16 MB; "
                                  "attached to the bus unless attach=false."),
            "delete": op("Remove a database file (admin token)", ("200", "CanDatabases",
                                                                 "removed"),
                         "NotFound", "SaveFailed", write=True),
        },
        "/can/buses/{bid}/signals": {"parameters": [bid], "get": op(
            "Decoded signals, latest values", ("200", "CanSignalValues", "values"),
            "NotFound", parameters=[q("messages", text="comma-separated message names")])},
        "/can/buses/{bid}/signals/messages": {"parameters": [bid], "get": op(
            "The messages and signals of the attached databases",
            ("200", "CanSignalMessages", "definitions"), "NotFound")},
        "/can/buses/{bid}/signals/history": {"parameters": [bid], "get": op(
            "A signal's recent values", ("200", "CanSignalHistory", "values"), "BadRequest",
            "NotFound", "Conflict", parameters=[q("message"), q("signal"),
                                                 q("since", "integer", "ns since the epoch")])},
        "/can/buses/{bid}/signals/decode": {"parameters": [bid], "get": op(
            "Decode one frame", ("200", "CanDecoded", "its signals"), "BadRequest",
            "NotFound", parameters=[q("id", text="\"123\" or \"18DAF110x\""),
                                    q("data", text="hex")])},
        "/can/buses/{bid}/signals/send": {"parameters": [bid], "post": op(
            "Send a frame by signal values", ("200", "CanSignalSent", "its result"),
            "BadRequest", "NotFound", "Conflict", "TooLarge", write=True,
            body=body("CanSignalSend"),
            description="The other signals at their start values (base start) or as the "
                        "bus last carried them (base last); the message's counter and "
                        "checksum filled in.")},
        "/can/buses/{bid}/restbus": {"parameters": [bid], "get": op(
            "The rest-bus simulation", ("200", restbus, "its state"), "NotFound")},
        **{f"/can/buses/{{bid}}/restbus/{what}": {"parameters": [bid], "post": op(
            text, ("200", restbus, "its state"), "BadRequest", "NotFound", "Conflict",
            "TooLarge", write=True, **({"body": body(schema)} if schema else {}))}
           for what, text, schema in (
               ("start", "Start the rest-bus simulation", "CanRestbusStart"),
               ("stop", "Stop the rest-bus simulation", ""),
               ("reset", "Simulated signals back to their start values", ""),
               ("send", "Send a simulated message once now", "CanRestbusSend"))},
        "/can/buses/{bid}/restbus/values": {"parameters": [bid], "put": op(
            "Set simulated signals' values", ("200", restbus, "its state"), "BadRequest",
            "NotFound", "Conflict", "TooLarge", write=True, body=body("CanRestbusValues"))},
    }


def tool_schemas() -> dict[str, Any]:
    """The schemas of the tools' answers and bodies (open: they grow)."""
    def obj(text: str, **props: Any) -> dict[str, Any]:
        return {**_OPEN, "description": text, **({"properties": props} if props else {})}

    s, i, b, arr = ({"type": "string"}, {"type": "integer"}, {"type": "boolean"},
                    {"type": "array", "items": _OPEN})
    return {
        "CanHealth": obj("platform, kernel, modules, blacklist, usb, interfaces, helper, "
                         "python_can, findings."),
        "CanBitTiming": obj("controller, clock, bitrate, sample_point, best, timings "
                            "[brp, tseg1, prop_seg, phase_seg1, tseg2, sjw, quanta, tq_ns, "
                            "bitrate, error_percent, sample_point, registers, settings], "
                            "count, linux, data, notes; or one setting (registers)."),
        "CanControllers": obj("controllers: name, title, nominal and data limits, clock.",
                              controllers=arr),
        "CanLogFrames": obj("frames: {id, rtr, fd, brs, len, data, t_ms}.", frames=arr,
                            count=i, truncated=b),
        "CanDiagnosis": obj("findings: {code, severity (error, warning, info), title, "
                            "explanation, evidence, suggestions, data}.", id=s, state=s,
                            findings=arr),
        "CanJobs": obj("jobs (newest first) and kinds {kind, transmits, configures, "
                       "params}.", id=s, jobs=arr, kinds=arr),
        "CanJob": obj("id, kind, bus, user, state (starting, running, done, cancelled, "
                      "error), verdict (pass, fail, null), progress {done, total, percent}, "
                      "params, result, summary, error."),
        "CanJobStart": {"type": "object", "required": ["kind"], "properties": {
            "kind": {"type": "string", "enum": ["canfdtest", "sequence", "id-sweep",
                                                "generator", "timing-matrix", "latency",
                                                "expect", "responder", "bitrate-scan"]},
            "params": {**_OPEN, "description": "the kind's parameters (GET .../jobs: "
                                               "kinds[].params has their defaults)"}}},
        "CanDatabases": obj("databases {name, attached, loaded, size, format, messages, "
                            "signals, nodes, error}, max_bytes, max_files.", id=s,
                            databases=arr),
        "CanSignalValues": obj("messages {name, id, count, ts, data, signals [name, value, "
                               "raw, text, unit, ts, min, max]}, databases, dropped, "
                               "decoding."),
        "CanSignalMessages": obj("messages with their signals (unit, minimum, maximum, "
                                 "choices, start value, e2e role), nodes."),
        "CanSignalHistory": obj("message, signal, unit, t_ms (ms since the epoch), "
                                "values."),
        "CanDecoded": obj("message (null: no database defines it), signals [name, value, "
                          "raw, text, unit]."),
        "CanSignalSend": {"type": "object", "required": ["message"], "properties": {
            "message": s, "values": {"type": "object", "additionalProperties": True},
            "base": {"type": "string", "enum": ["start", "last"], "default": "start"},
            "e2e": {"type": "boolean", "default": True}}},
        "CanSignalSent": obj("message, can_id, data, result (sent, queued, a refusal), "
                             "seq, ts."),
        "CanRestbus": obj("running, user, nodes, since, messages {name, id, cycle_ms, sent, "
                          "skipped, data, signals}, skipped, error, autostart, available."),
        "CanRestbusStart": {"type": "object", "properties": {
            "nodes": {"type": "array", "items": s, "description": "default: "
                                                                  "signals.simulate"}}},
        "CanRestbusSend": {"type": "object", "required": ["message"],
                           "properties": {"message": s}},
        "CanRestbusValues": {"type": "object", "properties": {
            "message": s, "signal": s, "value": {"description": "a number or a value's "
                                                                "name"},
            "values": arr}},
    }
