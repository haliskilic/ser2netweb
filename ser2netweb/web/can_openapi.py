"""The CAN part of the REST API's OpenAPI description (api.openapi_spec): the paths of
routes/can.py's calls under /can and their schemas, the bus's made from its config
dataclasses (ser2netweb/can/config.py) as the mapping's are."""
from __future__ import annotations

from typing import Any, Callable

from ..can import config as can_config
from ..can import stream
from ..can.backend import TDC_MAX, TDC_MODES, BusSettings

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
         ("CanMqtt", "value_format"): can_config.MQTT_VALUES,
         ("BusSettings", "tdc_mode"): TDC_MODES, ("CanBusSection", "tdc_mode"): TDC_MODES}
# the bus settings of driver tests: the same note in the stored bus (CanBusSection) and in
# PUT .../settings (BusSettings)
_MODE_NOTES = {
    "fd_non_iso": "CAN FD frames in the format before ISO 11898-1:2015 (Bosch's non-ISO "
                  "CAN FD, no stuff count in the CRC); needs fd. Linux: fd-non-iso; a "
                  "Kvaser through CANlib: its non-ISO mode (canOPEN_CAN_FD_NONISO).",
    "cc_len8_dlc": "Classic frames of 8 bytes may carry a DLC of 9 to 15, received and sent "
                   "so (POST .../send: \"dlc\"); else a frame with one is refused "
                   "(raw-dlc-off). Linux: cc-len8-dlc; a Kvaser through CANlib: sent with "
                   "canOPEN_ACCEPT_LARGE_DLC (a received one always shows).",
    "loopback": "The adapter's own frames come back to it and none go onto the bus (a test "
                "of the adapter alone). Linux: loopback; not through CANlib.",
    "presume_ack": "A frame nobody acknowledges counts as sent (a lone node keeps going). "
                   "Linux: presume-ack; not through CANlib.",
    "triple_sampling": "Three samples per bit (classic CAN at low bit rates). Linux: "
                       "triple-sampling; a Kvaser through CANlib: noSamp 3 (classic only, "
                       "read back).",
    "tdc_mode": "Transmitter delay compensation of the CAN FD data phase: \"\" leaves it to "
                "the driver (Linux turns it on in auto mode where the data phase allows "
                "it), auto (the controller measures tdcv), manual (tdcv as given), off. "
                "Needs fd. A Kvaser through CANlib compensates the delay itself: \"\" or "
                "auto (its own tdco; CANlib takes no TDC values).",
    "tdcv": f"Manual TDC: the transmitter delay, in CAN clock periods (0 to {TDC_MAX}, or "
            "what the adapter reports).",
    "tdco": "TDC auto and manual: the offset of the secondary sample point, in CAN clock "
            "periods (the bit-timing calculator suggests it: the data sample point). Auto "
            "without it (0): the driver computes it (Linux: the data sample point, where "
            "the data prescaler is 1 or 2; refused where it is not).",
    "tdcf": "TDC: the filter window, in CAN clock periods (0: not set; with tdco; adapters "
            "that have one).",
}
NOTES = {
    **{(cls, name): text for name, text in _MODE_NOTES.items()
       for cls in ("BusSettings", "CanBusSection")},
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
    ("CanTxPolicy", "burst_ms"): "(3.12.0) A session sending alone (no other one waiting, no "
                                 "periodic frame) may have up to this much bus time inside "
                                 "the adapter instead of the window (at most 32 frames; "
                                 "SocketCAN: at most the interface's txqueuelen), once "
                                 "`window` frames are confirmed; only on adapters that "
                                 "confirm each frame (echoes). 0 to 50 ms, default 8 (on); "
                                 "0: the window alone, the scheduling before 3.12.0.",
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
    "len": {"type": "integer"},
    "dlc": {"type": "integer", "description": "the data length code it carried: a classic "
                                              "frame's 9 to 15 (8 bytes, cc-len8-dlc) or "
                                              "its length, a CAN FD frame's code (0-15)"},
    "data": {"type": "string", "description": "hex"},
    "classes": {"type": "array", "items": {"type": "string"},
                "description": "an error frame's classes"}}}
_OUTGOING = {"type": "object", "required": ["id"], "properties": {
    "id": {"type": "string", "description": "\"123\", or \"18DAF110x\" for 29 bits"},
    "data": {"type": "string", "description": "hex; none for a remote request",
             "default": ""},
    "len": {"type": "integer", "description": "a remote request's DLC (else the data's "
                                              "length)"},
    "dlc": {"type": "integer", "minimum": 0, "maximum": 15,
            "description": "9 to 15: a classic frame of 8 data bytes that carries this DLC "
                           "(the bus must run cc_len8_dlc, else the result is raw-dlc-off); "
                           "0 to 8 (or a CAN FD frame's code) must be the one its length "
                           "has"},
    "rtr": {"type": "boolean", "default": False}, "fd": {"type": "boolean", "default": False},
    "brs": {"type": "boolean", "default": False},
    "ref": {"type": "integer", "description": "your own number, given back in its result"},
    "gap_us": {"type": "integer", "default": 0,
               "description": "not before this long after the previous frame of the call"},
    "max_age_ms": {"type": "integer", "default": 0,
                   "description": "given up when not sent within this long (0: the bus's "
                                  "tx.max_age_ms); POST .../send takes more than 600000 "
                                  "(10 minutes) as 600000"}}}
_SEND_ROW = {"type": "object", "properties": {
    "ref": {"type": "integer"},
    "result": {"type": "string", "description": "sent, queued (no result yet: not out "
               "within the time waited), expired, flushed, failed (error: no-ack, "
               "bus-off, lost, session-closed, cancelled, ...), or a refusal: stopped, "
               "listen-only, tx-disabled, not-allowed, locked, id-not-allowed, "
               "fd-on-classic-bus, raw-dlc-off, bad-frame, bad-length, rate-limit, "
               "queue-full"},
    "seq": {"type": "integer"}, "ts": {"type": "string"},
    "hw": {"type": "string"}, "error": {"type": "string"}}}
_SUMMARY = {"type": "object", "additionalProperties": {"type": "integer"},
            "description": "frames per result"}
_OPEN = {"type": "object", "additionalProperties": True}
_CAN_ID_ROW = {**_OPEN, "properties": {
    "id": {"type": "string"}, "can_id": {"type": "integer"},
    "count": {"type": "integer"}, "tx": {"type": "integer", "description": "of them sent "
                                                                          "by this adapter"},
    "len": {"type": "integer"}, "data": {"type": "string", "description": "the last, hex"},
    "fd": {"type": "boolean"}, "brs": {"type": "boolean"}, "rtr": {"type": "boolean"},
    "last_ts": {"type": "string", "description": "ns since the epoch (as text)"},
    "age_ms": {"type": "number"},
    "period_min_ms": {"type": "number", "nullable": True},
    "period_avg_ms": {"type": "number", "nullable": True},
    "period_max_ms": {"type": "number", "nullable": True},
    "steady_s": {"type": "number", "description": "how long it has come without a pause of "
                                                  "more than 3 average periods"},
    "timeout": {"type": "boolean", "description": "nothing came for more than 3 average "
                                                  "periods, after it came steadily for at "
                                                  "least 10 s (a request and its answer, or "
                                                  "a short test run, stop without a "
                                                  "timeout)"}}}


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
            props["live_change"] = {
                "type": "string", "nullable": True, "readOnly": True,
                "description": "How the live bus differs from its default (config.json): "
                               "null, changed, added (1.7.0)"}
            props["saved"] = {"type": "boolean", "readOnly": True,
                              "description": "In the answer to a change: false (it is "
                                             "live until POST .../save-default)"}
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
                         "error), error, adapter, link (state, tec, rec, ..., detail), "
                         "settings (wanted, actual, differs), rates, totals, tx, sessions, "
                         "locks, periodic, ring (frames, first_seq, last_seq), since (when "
                         "this run of the bus started: a new run numbers its frames from 1 "
                         "again). link.detail.reported_state: what the driver still "
                         "reports when ser2netweb takes error passive or warning as over "
                         "(a driver without error counters that reports the way in but not "
                         "the way out); link.state is then error-active."},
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
            "since": {"type": "number", "nullable": True, "description": (
                "when this run of the bus started (seconds since 1970, as in its status): "
                "another one than at the call before means that the numbers began anew")},
            "frames": {"type": "array", "items": {"$ref": "#/components/schemas/CanFrame"}},
            "first_seq": {"type": "integer"}, "last_seq": {"type": "integer"},
            "missed": {"type": "integer", "description": "frames after `after` the ring no "
                                                         "longer has"},
            "next": {"type": "integer", "description": "the `after` to ask for next"}}},
        "CanIds": {"type": "object", "properties": {
            "id": {"type": "string"}, "ids": {"type": "array", "items": _CAN_ID_ROW,
                                              "description": "one row per identifier"}}},
        "CanOutgoing": _OUTGOING,
        "CanSendBody": {"oneOf": [{"$ref": "#/components/schemas/CanOutgoing"},
                                  {"type": "array", "maxItems": stream.MAX_BATCH,
                                   "items": {"$ref": "#/components/schemas/CanOutgoing"}}]},
        "CanSendResult": {"type": "object", "properties": {
            "id": {"type": "string"},
            "batch": {"type": "string", "nullable": True, "description": (
                "the send's frames for GET and DELETE .../send/{batch} (API 1.13.0); "
                "null when the bus has 64 sends running already, or the caller 16 there "
                "(the send goes on, its results can't be asked for later)")},
            "done": {"type": "boolean", "description": "every frame has its result (API "
                                                       "1.13.0)"},
            "results": {"type": "array", "items": _SEND_ROW},
            "summary": _SUMMARY}},
        "CanSendBatch": {"type": "object", "properties": {
            "id": {"type": "string", "description": "the bus's id"},
            "batch": {"type": "string"},
            "state": {"type": "string", "enum": ["running", "done"], "description": (
                "done: every frame has its final result. A send ends when every frame "
                "has one, when its bus stops, restarts or is deleted, or once its longest "
                "max_age and 2 s more went by; a frame without a final result then "
                "(still queued, or already in the adapter, which may have gone out all "
                "the same) is failed with the error session-closed")},
            "created": {"type": "number", "description": "Unix time"},
            "finished": {"type": "number", "nullable": True,
                         "description": "Unix time (null while running)"},
            "summary": _SUMMARY,
            "results": {"type": "array", "items": _SEND_ROW,
                        "description": "in the order of the frames sent (left out with "
                                       "results=false)"}}},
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
        "CanLockState": {"type": "object", "properties": {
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
            "saved": {"type": "boolean", "description": "start, stop: false (live)"},
            "live_change": {"type": "string", "nullable": True},
            "status": {"$ref": "#/components/schemas/CanBusStatus"},
            "warning": {"type": "string", "description": (
                "not sent since 3.4.0, where a start or stop is live and writes nothing to "
                "config.json (before: a stop that config.json could not keep)")},
            "ok": {"type": "boolean"},
            "flushed": {"type": "integer"},
            "seconds": {"type": "integer"},
            "settings": _OPEN}},
        "CanDeleted": {"type": "object", "properties": {
            "deleted": {"type": "string"}, "saved": {"type": "boolean"},
            "live_change": {"type": "string", "nullable": True, "description": (
                "removed: config.json still has it (save-default deletes it there and its "
                "files with it); null: it existed live only")}}},
    })
    out.update(tool_schemas())
    out.update(record_schemas())
    return out


def paths(op: Callable[..., dict], body: Callable[[str], dict], save_text: str = "",
          revert_text: str = "") -> dict[str, Any]:
    """The CAN paths (relative to /api/v1); `op`: api.openapi_spec's operation maker,
    `body(schema)`: a JSON request body of that schema; `save_text`, `revert_text`: what
    save-default and revert do (api.LIVE_SAVE_TEXT, api.LIVE_REVERT_TEXT)."""
    bid = {"name": "bid", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "the bus's id"}
    lifecycle = ("start: switch the bus on (enabled: a live change) and start it; stop: "
                 "stop it and switch it off; restart: start its engine afresh (its clients "
                 "are closed). `changed`: false when it was so already.")
    return {
        "/can/adapters": {"get": op(
            "CAN adapters a bus can use", ("200", "CanAdapters", "adapters"),
            description="The CAN interfaces of the server (Linux), what python-can finds, "
                        "and the simulated bus; `used_by`: the buses that use one; `modes`: "
                        "the modes for driver tests and TDC its driver has (null: it does "
                        "not say), `lacks`: those it is known to lack all the same (a Linux "
                        "interface without TDC limits: tdc-auto, tdc-manual).")},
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
        "/can/buses/{bid}/default": {"parameters": [bid], "get": op(
            "A CAN bus's default (what config.json has)",
            ("200", "CanBus", "the default; `live_change`: how the live bus differs from it"),
            "NotFound", description="What the next start of ser2netweb runs, its secrets "
            "masked. 404 for a bus that exists live only (added and not saved yet). The "
            "adapter settings set on the running bus (PUT .../settings) are a live change "
            "of its `bus` section.")},
        "/can/buses/{bid}/save-default": {"parameters": [bid], "post": op(
            "Save a CAN bus's live settings as its default (admin token)",
            ("200", "LiveResult", "saved (`change`: null when it had no live change)"),
            "NotFound", "LiveConflict", "SaveFailed", write=True,
            description=save_text + " The adapter settings set on the running bus are "
            "kept too. Admin tokens only (403).")},
        "/can/buses/{bid}/revert": {"parameters": [bid], "post": op(
            "Put a CAN bus back to its default (admin token)",
            ("200", "LiveResult", "put back (`change`: null when it had no live change)"),
            "NotFound", "LiveConflict", write=True,
            description=revert_text + " A bus whose adapter settings were set live starts "
            "afresh with the default ones. Admin tokens only (403).")},
        "/can/buses/{bid}/status": {"parameters": [bid], "get": op(
            "A CAN bus's live status", ("200", "CanBusStatus", "status"), "NotFound")},
        "/can/buses/{bid}/ids": {"parameters": [bid], "get": op(
            "The identifiers seen on a CAN bus", ("200", "CanIds", "one row per id"),
            "NotFound")},
        "/can/buses/{bid}/frames": {"parameters": [bid], "get": op(
            "Frames of the ring buffer", ("200", "CanFrames", "frames after `after`"),
            "BadRequest", "NotFound", parameters=[
                {"name": "after", "in": "query", "schema": {"type": "integer", "default": 0},
                 "description": "a sequence number: the frames after it. One past the bus's "
                                "last frame is of a count before the bus started anew (it "
                                "numbers from 1 again): the ring from its start"},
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
            body=body("CanSendBody"), parameters=[
                {"name": "wait", "in": "query", "schema": {
                    "type": "number", "minimum": 0, "maximum": 30, "default": 1},
                 "description": "seconds to wait for the frames' results (0: answer at "
                                "once; digits, a fraction after a dot; API 1.13.0)"}],
            description="One frame or a list (or {\"frames\": [...]}). Waits up to "
                        "`wait` seconds (one by default) for the frames' echoes: each "
                        "result is sent (with seq, ts, hw of its echo), a refusal code, "
                        "expired, failed, or queued (not out yet). The send goes on after "
                        "the answer: `batch` names it for GET .../send/{batch}, which "
                        "reports every frame's final result. A frame's max_age_ms above "
                        "600000 is taken as 600000.")},
        "/can/buses/{bid}/send/{batch}": {
            "parameters": [bid, {"name": "batch", "in": "path", "required": True,
                                 "schema": {"type": "string"},
                                 "description": "the `batch` of POST .../send's answer"}],
            "get": op("What became of a send's frames", ("200", "CanSendBatch",
                                                         "the send"),
                      "BadRequest", "NotFound", operator=True, parameters=[
                          {"name": "wait", "in": "query", "schema": {
                              "type": "number", "minimum": 0, "maximum": 30, "default": 0},
                           "description": "seconds to wait for the send to end first "
                                          "(digits, a fraction after a dot)"},
                          {"name": "results", "in": "query",
                           "schema": {"type": "boolean", "default": True},
                           "description": "false (or 0): the summary only"}],
                      description="The send's state and each frame's result, as POST "
                                  ".../send answers them, until every frame has its final "
                                  "one; with `wait`, once the send has ended or after that "
                                  "many seconds. Its sender's token or account and admin "
                                  "tokens; another's send, one that ended more than 10 "
                                  "minutes ago (or before a restart of ser2netweb) is 404. "
                                  "At most 64 per bus are kept, the oldest that ended goes "
                                  "first, and 16 running ones of one sender per bus. "
                                  "Operator and admin tokens."),
            "delete": op("Drop a send's queued frames", ("200", "CanSendBatch",
                                                         "the send, as GET answers it"),
                         "BadRequest", "NotFound", write=True, parameters=[
                             {"name": "results", "in": "query",
                              "schema": {"type": "boolean", "default": True},
                              "description": "false (or 0): the summary only"}],
                         description="Its frames still queued are failed with the error "
                                     "cancelled. Those already in the adapter can't be "
                                     "taken back: they go out (or fail), or the send ends "
                                     "at its time limit (failed session-closed); the "
                                     "answer waits up to a second for them. A send that "
                                     "has ended stays as it is."),
        },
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
            description="Fields left out stay as wanted now (switching fd off also takes "
                        "fd_non_iso and the TDC settings back to not asked for, and a "
                        "tdc_mode the values it can't have to 0: tdcv, tdco and tdcf for "
                        "\"\" and off, tdcv for auto; unless named; a PATCH of the bus and "
                        "the stream's settings op do the same; a new bit rate or sample "
                        "point takes the time segments of the old one back to 0). Applied "
                        "at once, a live change of the bus's `bus` section (POST "
                        ".../save-default keeps it, .../revert undoes it). Admin tokens; "
                        "operator tokens where the bus has "
                        "tx.operators_may_configure and nobody else holds its settings "
                        "lock. An adapter that can't be changed from here, or can't do a "
                        "mode asked for (its status' adapter.caps: fd-non-iso, "
                        "cc-len8-dlc, loopback, presume-ack, triple-sampling, tdc-auto, "
                        "tdc-manual), answers ok: false with the warning that says why.")},
        "/can/buses/{bid}/flush": {"parameters": [bid], "post": op(
            "Drop what is not on the wire yet", ("200", "CanAction", "flushed"),
            "NotFound", "Conflict", write=True,
            description="The adapter's queue and every client's queued frames. `flushed` "
                        "counts the frames dropped, the beats of periodic frames that were "
                        "in the adapter too (a periodic frame itself goes on). `ok` false "
                        "with `error` when the adapter's queue could not be dropped.")},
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
        **record_paths(op, body, bid),
        "/can/buses/{bid}/lock": {
            "parameters": [bid],
            "post": op("Take the transmit and/or settings lock", ("200", "CanLockState",
                                                                   "taken"),
                       "BadRequest", "NotFound", "Conflict", "TooLarge", write=True,
                       body=body("CanLockBody")),
            "delete": op("Release locks", ("200", "CanLockState", "released"), "NotFound",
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
                         "NotFound", "SaveFailed", write=True,
                         description="Detached live (a live change of the bus); the file "
                                     "is deleted once a reading of the bus's databases "
                                     "under way has ended (at most 10 s, then up to 2 s "
                                     "more while another handle holds the file open), "
                                     "unless the bus's default (config.json) attaches it, "
                                     "or the bus again by then: the answer has "
                                     "`\"kept\": true`, and the file goes once neither "
                                     "attaches it (POST .../save-default). A file that "
                                     "can't be deleted: 500 save_failed, detached all the "
                                     "same (DELETE it again)."),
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
        "CanLogFrames": obj("frames: {id, rtr, fd, brs, len, data, t_ms}; unreadable: what of "
                            "the file could not be read (unreadable_first: why, the first).",
                            frames=arr,
                            count=i, truncated=b),
        "CanDiagnosis": obj("findings: {code, severity (error, warning, info), title, "
                            "explanation, evidence, suggestions, data}. Among the codes: "
                            "repeats-unacked (warning: the adapter only listens and one "
                            "frame repeats back to back, as its sender gets no "
                            "acknowledgement; data.ids), earlier-trouble (info: the last "
                            "minute is clean, the minutes before it had bus-offs or error "
                            "frames; data.bus_offs, errors, ago_s), adapter-lent (info: the "
                            "adapter is lent out over USB/IP).", id=s, state=s,
                            findings=arr),
        "CanJobs": obj("jobs (newest first) and kinds {kind, transmits, configures, "
                       "params}.", id=s, jobs=arr, kinds=arr),
        "CanJob": obj("id, kind, bus, user, state (starting, running, done, cancelled, "
                      "error), verdict (pass, fail, null), progress {done, total, percent}, "
                      "params, result, summary, error. An expect job's result lists the "
                      "first 200 of its missing, different, extra and timing entries each "
                      "(of the timing ones those out of tolerance first); missing_count, "
                      "different_count, extra_count and timing_count have the full numbers, "
                      "timing_failures how many were out of tolerance; its params show the "
                      "first 200 expected and stimulus frames."),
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


def record_paths(op: Callable[..., dict], body: Callable[[str], dict],
                 bid: dict[str, Any]) -> dict[str, Any]:
    """The recordings' paths (routes/can_record.py): a bus's trace files, the flight
    recorder, captures, replays; the serial + CAN timelines."""
    from ..can.config import RECORD_FORMATS
    job = {"name": "job", "in": "path", "required": True, "schema": {"type": "string"}}
    name = {"name": "name", "in": "path", "required": True, "schema": {"type": "string"},
            "description": "a name of the bus's own list (GET .../recordings)"}

    def q(key: str, kind: str = "string", text: str = "", **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"name": key, "in": "query", "schema": {"type": kind, **extra}}
        if text:
            out["description"] = text
        return out

    def download(summary: str, media: str, text: str, *errors: str,
                 parameters: list[dict[str, Any]] | None = None,
                 operator: bool = False) -> dict[str, Any]:
        """A GET that answers a file (not JSON): op()'s errors, its own 200."""
        out = op(summary, ("200", "CanDeleted", text), *errors, operator=operator,
                 parameters=parameters)
        out["responses"]["200"] = {"description": text, "content": {media: {
            "schema": {"type": "string", "format": "binary"}}}}
        return out

    window = [q("format", enum=list(RECORD_FORMATS), text="default candump (blf needs "
                                                           "python-can)"),
              q("gzip", "boolean", "compress the file (.gz; not blf)"),
              q("start_ns", text="ns since the epoch (the frames' ts)"),
              q("end_ns", text="ns since the epoch"),
              q("last_s", "number", "the last this many seconds (instead of start_ns)"),
              q("after_seq", "integer", "the frames after this sequence number"),
              q("until_seq", "integer", "up to this sequence number"),
              q("ids", text="identifiers and ranges as tx.allow_ids (100-1FF, 7DF, "
                            "18DA0000x-18DAFFFFx)"),
              q("exclude", "boolean", "every identifier but those"),
              q("errors", "boolean", "error frames (default true)"),
              q("rx", "boolean", "frames received (default true)"),
              q("tx", "boolean", "frames this adapter sent (default true)"),
              q("python_can", "boolean", "a file python-can 4.6 reads (candump without raw "
                                         "DLC and comments, its CSV)"),
              q("notes", "boolean", "comments where frames are missing (default true)"),
              q("label", text="a part of the file name")]
    capture_errors = ("BadRequest", "NotFound", "Conflict", "TooLarge")
    replay_ops = {
        "pause": ("Pause a replay", "", "Step sends frames while it is paused."),
        "resume": ("Resume a replay", "", "From here, with the file's times again."),
        "step": ("Send the next frames of a replay", "CanReplayStep",
                 "In step mode or while it is paused."),
        "step-mode": ("Switch a replay's step mode", "CanReplayStepMode",
                      "On: frames only on step; off: the file's times again from the next "
                      "frame."),
        "stop": ("Stop a replay", "", "What is not sent yet is dropped."),
    }
    timeline = {"description": "operator and admin tokens (a timeline shows what is sent to "
                               "a serial device too)"}
    return {
        "/can/buses/{bid}/recordings": {
            "parameters": [bid],
            "get": op("A bus's recordings", ("200", "CanRecordings", "files and settings"),
                      "NotFound", description="The files of traces/can (the continuous "
                      "trace, captures, exports), newest first (`writing`: being written "
                      "now), the continuous trace's state, the record settings, the "
                      "retention and the formats this server writes."),
            "post": op("Keep the ring as a file of the bus", ("201", "CanJob",
                                                              "the export job, ended (202: "
                                                              "still running)"),
                       *capture_errors, write=True, body=body("CanExport"),
                       description="An export job of the token's user into a new file of "
                                   "traces/can. 201 says that the job ended, not that it "
                                   "worked: look at `state` (error: `error` says why, and "
                                   "there is no file)."),
            "delete": op("Delete every recording of a bus", ("200", "CanFilesDeleted",
                                                             "deleted, and what was not"),
                         "NotFound", write=True,
                         description="Files being written are left (failed)."),
        },
        "/can/buses/{bid}/recordings/{name}": {
            "parameters": [bid, name],
            "get": download("Download a recording", "application/octet-stream",
                            "the file as it is now (one being written: what it has so far)",
                            "NotFound"),
            "delete": op("Delete a recording", ("200", "CanFilesDeleted", "deleted"),
                         "NotFound", "Conflict", write=True,
                         description="409 for a file being written (stop its recording "
                                     "first)."),
        },
        "/can/buses/{bid}/ring": {"parameters": [bid], "get": download(
            "The ring buffer as a log file (flight recorder)", "application/octet-stream",
            "the log file; X-Frames, X-First-Seq, X-Last-Seq, X-Missing tell what it has",
            "BadRequest", "NotFound", "Conflict", parameters=window)},
        "/can/buses/{bid}/captures": {
            "parameters": [bid],
            "get": op("A bus's captures", ("200", "CanCaptures", "captures, newest first"),
                      "NotFound"),
            "post": op("Arm or start a capture", ("201", "CanJob", "armed (result.phase "
                                                             "armed) or recording"),
                       *capture_errors, write=True, body=body("CanCapture"),
                       description="As the token's user, into traces/can: a start trigger "
                                   "(none: at once), pre_s from the ring, post_s or a stop "
                                   "trigger, limits, rotation, a filter. Counts toward the "
                                   "bus's jobs (4 at a time)."),
        },
        "/can/buses/{bid}/captures/{job}": {"parameters": [bid, job], "get": op(
            "A capture's state", ("200", "CanJob", "result: phase, trigger, frames, lost, "
                                               "files, end_reason"), "NotFound")},
        "/can/buses/{bid}/captures/{job}/stop": {"parameters": [bid, job], "post": op(
            "Stop a capture", ("200", "CanJob", "ended (done)"), "NotFound", write=True,
            description="Its owner's or an admin token; the files stay.")},
        "/can/buses/{bid}/captures/{job}/fire": {"parameters": [bid, job], "post": op(
            "Trigger a capture", ("200", "CanJob", "its state"), "BadRequest", "NotFound",
            "TooLarge", write=True, body=body("CanFire"),
            description="Starts an armed capture (whatever its start trigger), or ends a "
                        "recording one that has a stop trigger, after its post_s.")},
        "/can/buses/{bid}/replays": {
            "parameters": [bid],
            "get": op("A bus's replays", ("200", "CanReplays", "replays, newest first"),
                      "NotFound"),
            "post": op("Replay a log file into the bus", ("201", "CanJob", "started"),
                       *capture_errors, write=True,
                       body={"required": True, "content": {
                           "application/json": {"schema": {
                               "$ref": "#/components/schemas/CanReplay"}},
                           "application/octet-stream": {"schema": {
                               "type": "string", "format": "binary"}}}},
                       parameters=[q("name", text="an uploaded file's name (its extension "
                                                  "and .gz tell the format)"),
                                   q("speed", "number"), q("loops", "integer", "0: endless"),
                                   q("start_s", "number"), q("end_s", "number"), q("ids"),
                                   q("exclude", "boolean"),
                                   q("remap", text="123=456, 18DAF110x=7E0"), q("bus"),
                                   q("direction", enum=["all", "rx", "tx"]),
                                   q("gap_ms", "number"), q("loop_gap_ms", "number"),
                                   q("step", "boolean"), q("late_ms", "number"),
                                   q("format"), q("max_age_ms", "integer"),
                                   q("asap", "boolean", "as fast as the bus takes them")],
                       description="As the token's user, through the bus's transmit policy "
                                   "and locks. JSON {\"file\": a recording of the bus, "
                                   "...the replay's settings}; or the log file itself as the "
                                   "body (candump, ASC, CSV, TRC, pcapng, pcap, BLF, also "
                                   ".gz; up to 256 MB, kept while it plays) with the "
                                   "settings as query parameters. 409 with reason: stopped, "
                                   "listen-only, tx-disabled, locked, busy."),
        },
        "/can/buses/{bid}/replays/history": {"parameters": [bid], "post": op(
            "Replay the bus's traffic history into the bus", ("201", "CanJob", "started"),
            *capture_errors, write=True, body=body("CanHistoryReplay"),
            description="A time range or one session of the bus's traffic history, as the "
                        "token's user (operator or admin), through the bus's transmit policy "
                        "and locks: the same replay job as a file's (listed and controlled "
                        "under .../replays/{job}; result.source history). Frames that never "
                        "reached the bus and error frames are never sent. 404 for a bus "
                        "without a history or a session it no longer has; 409 with reason: "
                        "stopped, listen-only, tx-disabled, locked, busy.")},
        "/can/buses/{bid}/replays/history/preview": {"parameters": [bid], "get": op(
            "What a replay of the bus's traffic history would send",
            ("200", "CanHistoryPreview", "frames, rx, tx, first and last time, ids"),
            "BadRequest", "NotFound", operator=True,
            parameters=[q("from", text="ns since the epoch or RFC 3339"),
                        q("to", text="ns since the epoch or RFC 3339 (default: now)"),
                        q("session", "integer", "a session of the history"),
                        q("direction", enum=["all", "rx", "tx"],
                          text="default all (tx with a session)"),
                        q("ids"), q("exclude", "boolean")],
            description="Counted for at most a few seconds: `complete` false when it "
                        "stopped there. Operator and admin tokens.")},
        "/can/buses/{bid}/replays/{job}": {"parameters": [bid, job], "get": op(
            "A replay's progress", ("200", "CanJob", "result: frames, sent, late, lag, "
                                                 "position_s, paused, step_mode"),
            "NotFound")},
        **{f"/can/buses/{{bid}}/replays/{{job}}/{what}": {"parameters": [bid, job], "post": op(
            text, ("200", "CanJob", "its state"), "BadRequest", "NotFound", "TooLarge",
            write=True, description=f"{more} Its owner's or an admin token.",
            **({"body": body(schema)} if schema else {}))}
           for what, (text, schema, more) in replay_ops.items()},
        "/can/timelines": {
            "get": op("Serial + CAN timelines", ("200", "CanTimelines", "timelines and "
                                                                     "the sources"),
                      operator=True, **timeline),
            "post": op("Start a timeline", ("201", "CanTimeline", "started"),
                       "BadRequest", "NotFound", "Conflict", "TooLarge", write=True,
                       body=body("CanTimelineStart"),
                       description="CAN buses and serial mappings on one time line, with "
                                   "cross triggers (rules): a serial text marks the CAN "
                                   "side and can start a capture with its history; a CAN "
                                   "condition marks the serial side (and its trace)."),
        },
        "/can/timelines/{job}": {
            "parameters": [job],
            "get": op("A timeline's state", ("200", "CanTimeline", "the timeline"),
                      "NotFound", operator=True, **timeline),
            "delete": op("Remove a timeline", ("200", "CanDeleted", "removed"), "NotFound",
                         write=True, description="Ends it and lets go of what it holds; "
                                                 "its owner's or an admin token."),
        },
        "/can/timelines/{job}/stop": {"parameters": [job], "post": op(
            "Stop a timeline", ("200", "CanTimeline", "ended; its items stay readable"),
            "NotFound", write=True)},
        "/can/timelines/{job}/items": {"parameters": [job], "get": op(
            "A timeline's items", ("200", "CanTimelineItems", "items after `after`"),
            "BadRequest", "NotFound", operator=True, parameters=[
                q("after", "integer", "a sequence number: the items after it"),
                q("limit", "integer", "default 500, at most 5000"),
                q("sources", text="comma-separated: can:<bus id>, serial:<mapping id>")],
            **timeline)},
        "/can/timelines/{job}/export": {"parameters": [job], "get": download(
            "Export a timeline's window", "text/plain", "text, CSV or JSON", "BadRequest",
            "NotFound", "Conflict", operator=True, parameters=[
                q("format", enum=["text", "csv", "json"]),
                q("start_ns", text="ns since the epoch"), q("end_ns", text="ns since the epoch"),
                q("sources", text="comma-separated: can:<bus id>, serial:<mapping id>")])},
    }


def record_schemas() -> dict[str, Any]:
    """The schemas of the recordings' answers and bodies (open: they grow)."""
    def obj(text: str, **props: Any) -> dict[str, Any]:
        return {**_OPEN, "description": text, **({"properties": props} if props else {})}

    s, n, b, arr = ({"type": "string"}, {"type": "number"}, {"type": "boolean"},
                    {"type": "array", "items": _OPEN})
    trigger = obj("kind: frame (can_id, mask, data, data_mask: hex), error (classes), state "
                  "(states: error-active, error-warning, error-passive, bus-off), signal "
                  "(signal: {message, signal, op, value, low, high}), serial (mapping, "
                  "pattern, regex, direction rx|tx|both), external (POST .../fire); note.",
                  kind={"type": "string", "enum": ["frame", "error", "state", "signal",
                                                   "serial", "external"]})
    filt = obj("ids (as tx.allow_ids), exclude, errors, rx, tx.")
    return {
        "CanRecordings": obj("files [name, size, time (s since the epoch), format, gzip, "
                             "writing], bytes, trace (the continuous trace's state or null), "
                             "record (the settings), keep {max_age_days, max_mb}, formats "
                             "{format: writable here}, upload_max.", id=s, files=arr),
        "CanFilesDeleted": obj("deleted (names), failed [{name, detail}].", deleted=arr,
                               failed=arr),
        "CanExport": obj("label, format, gzip, notes, python_can, start_ns, end_ns (ns as "
                         "text or numbers), last_s, after_seq, until_seq, filter.",
                         filter=filt),
        "CanCapture": obj("label, format (candump, asc, csv, trc, pcapng, blf), gzip, notes, "
                          "python_can, start (a trigger; null: at once), stop (a trigger), "
                          "pre_s, post_s (null: until stopped), max_s, max_mb, "
                          "arm_timeout_s, rotate_mb, rotate_minutes, filter.",
                          start=trigger, stop=trigger, filter=filt, pre_s=n,
                          post_s={"type": "number", "nullable": True}),
        "CanCaptures": obj("captures (CanJob, newest first).", id=s, captures=arr),
        "CanFire": obj("detail: a text for the file's note.", detail=s),
        "CanReplay": obj("file (a recording of the bus), speed, asap (as fast as the bus "
                         "takes them, the times ignored), loops (0 endless), start_s, "
                         "end_s, ids, exclude, remap {id: id}, bus, direction (all, rx, tx), "
                         "gap_ms, loop_gap_ms, step, late_ms, format, max_age_ms.",
                         file=s, speed=n, step=b, asap=b),
        "CanReplays": obj("replays (CanJob, newest first), upload_max.", id=s, replays=arr),
        "CanHistoryReplay": obj("from, to (ns since the epoch as a number or text, or RFC "
                                "3339; to: default now, never later), session (a session of "
                                "the history: its own frames, with direction all or rx also "
                                "those received while it was open), direction (all, rx: "
                                "frames received from the bus, tx: frames ser2netweb's "
                                "sessions sent; default all, tx with a session), speed, asap "
                                "(as fast as the bus takes them), loops (0 endless), start_s, "
                                "end_s (from the range's first frame), ids, exclude, remap "
                                "{id: id}, gap_ms, loop_gap_ms, step, late_ms, max_age_ms. "
                                "from or session is needed.", session={"type": "integer"},
                                speed=n, asap=b, step=b),
        "CanHistoryPreview": obj("id, frames, rx, tx, skipped, first_ts, last_ts (ns as "
                                 "text), duration_s, ids [{id, count}], distinct_ids, "
                                 "complete, from, to, session.", frames={"type": "integer"},
                                 complete=b),
        "CanReplayStep": obj("count: frames, 1 to 10000.", count={"type": "integer"}),
        "CanReplayStepMode": {"type": "object", "required": ["on"], "properties": {"on": b}},
        "CanTimelines": obj("timelines (CanTimeline, newest first), sources {buses [id, "
                            "name, running], mappings [id, name, enabled]}.",
                            timelines=arr),
        "CanTimeline": obj("As CanJob (kind timeline), with buses, mappings, labels {source: "
                           "name}, result {sources, counts, lost, items, first_seq, "
                           "last_seq, dropped, late, end_reason}."),
        "CanTimelineStart": obj("buses, mappings (ids), rules [{kind serial|can, label, "
                                "mapping, pattern, regex, direction, bus, trigger (frame, "
                                "error or state), mark, annotate, capture (a capture without "
                                "start), capture_bus, holdoff_ms}], max_items, max_mb, "
                                "hold_ms, max_s, label.", buses=arr, mappings=arr, rules=arr),
        "CanTimelineItems": obj("items [seq, ts, source, kind (frame, data, mark, lost), dir, "
                                "id, len, data, fd, brs, rtr, err, bus_seq, text, decoded], "
                                "first_seq, last_seq, dropped, state.", items=arr),
    }
