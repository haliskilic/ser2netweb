"""A CAN bus on an MQTT broker (config: the bus's `mqtt` section, off by default): its
frames, its decoded signals, its state, and a command topic that sends frames through the
bus's transmit policy. The connection is engine/mqtt_pub.MqttPublisher's, with the same
settings as a mapping's MQTT (TLS, MQTT 5, the Will); paho-mqtt is optional as there (the
bridge then says why it is off).

Plain topics, under mqtt.base_topic:
  <base>/status            "online" / "offline", retained (the Will);
  <base>/bus               the bus's state as JSON, retained: on every change of its state
                           and every mqtt.status_s;
  <base>/frames/<id>       mqtt.frames "json": each frame as JSON (as the REST API writes
                           frames; error frames on <base>/frames/err), only the identifiers
                           of mqtt.frame_ids (tx.allow_ids' syntax; "" = all);
  <base>/frames            mqtt.frames "batch": a JSON list of the frames of each
                           mqtt.batch_ms (at most BATCH_MAX frames a message);
  <base>/signals/<message>/<signal>
                           each decoded signal (mqtt.signals), the value as text or as JSON
                           {value, raw, unit, text, ts} (mqtt.value_format), retained with
                           mqtt.retain; a message's values at most once per
                           mqtt.signals_ms, a signal only when its value changed (all of them
                           again after a reconnect);
  <base>/send              with mqtt.commands: frames to send, answered on
                           <base>/send/result (QoS 1 at least, never retained), see below.
Frames a slow broker connection can't take are dropped (the oldest; at most FRAME_QUEUE wait
here) and counted in <base>/bus ("mqtt": {"frames_dropped"}). paho gets only a little ahead of
what the broker takes: at QoS 0 its own queue has no limit and would hold up its keepalive, at
QoS 1 and 2 a full one also refuses the signals and the commands' answers. While the broker is
away frames are dropped and counted at QoS 0; at QoS 1 and 2 paho keeps AWAY_MESSAGES of them
(AWAY_MAX bytes) for the next connect, and the newest FRAME_QUEUE after those wait here.

Sparkplug B (mqtt.payload_format "sparkplug_b"): the bus is the edge node
spBv1.0/<group>/…/<node> (node: mqtt.sparkplug_node_id, else the bus's name), each message
of its databases a device, its signals the device's metrics (Boolean for a one-bit flag,
Int64 for whole numbers, Double else). NBIRTH / DBIRTH after each connect, DDATA by
exception (at most once per mqtt.signals_ms per message), NDEATH as the Will and at the
stop, bdSeq kept per edge node in the bus's folder, NCMD rebirth and the primary host's
STATE as engine/sparkplug_node.SparkplugNode does them (this is a subclass of it). A DCMD
sets signals of its message: with mqtt.commands, a frame of that message with those values
(the others as the bus last carried them) goes through the transmit policy, and what was
sent comes back in a DDATA; refused, the values the bus has are sent back. The plain topics
above stay available beside it when mqtt.base_topic is set.

A command on <base>/send: one frame {"id": "123", "data": "0102", "fd": false, "brs":
false, "rtr": false, "len": n (remote frames)}, or a message {"message": "Engine",
"signals": {"Speed": 50}, "base": "start" | "last"} (with its counter and checksum filled
in), each with an optional "ref" given back; or {"ref": …, "frames": [up to 64 of these]},
or a list of them. The answer: {"ref", "ok", "result": "sent" | a refusal code, "seq", "ts",
"error"} for one, {"ref", "ok", "results": [...]} for several. id and data are text and
fd, brs and rtr true or false, as in the REST API; a whole number there is read as hex
digits, as 3.12.0 did ({"id": 123} is 0x123), and the log says so once per start of the
bridge. It is sent by the session
"mqtt" of the user "mqtt:<broker>" (operator); a retained command (the broker's copy, sent
again on every subscribe) is never sent.

The databases are read in the background (after an upload, an attach, the bus's start): a
command that names a message (a DCMD always does) while they are read waits for that
reading, at most signals.LOAD_WAIT_S after it came, and is then handled as usual (refused
as before when no database is attached or its reading failed). The commands that come
after it, on <base>/send or as DCMDs, wait behind it: one queue per bus, so they go out
in the order they came (at most HELD_MAX wait; one more is refused), handed on one at a
time once the reading ends (the event loop runs between two). A command too large to be
read is refused as it comes, never held. Those still waiting when the bridge stops, for the
databases or for the result of a frame (one the adapter has already may still go out), are
answered "stopped" with why: the bus stopped, the bridge restarted for new settings, or
MQTT was switched off."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import threading
import time
from collections import deque
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Optional

from . import signals as can_signals
from .config import CanBusConfig, ConfigError, allow_ids_ranges, hex_bytes, id_allowed
from .frame import (CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_TX, Frame, TxRequest,
                    fmt_id, parse_id)
from .signals import SignalsError, json_number, unpack

if TYPE_CHECKING:
    from ..engine.mqtt_pub import MqttPublisher
    from .decode.dbc import MessageDef, SignalDef
    from .hub import CanHub, Session
    from .signals import BusSignals, SignalIndex, SignalUpdate

CMD_MAX_BYTES = 64 * 1024        # a larger command is refused unread
CMD_MAX_FRAMES = 64
FRAME_QUEUE = 20_000             # frames waiting for the broker connection
OUT_MAX = 256 * 1024             # bytes of frames handed to paho at a time, once it has sent
                                 # what it had (QoS 1, 2: unacknowledged at most)
OUT_MESSAGES = 2000              # ... and messages
AWAY_MAX = 32 * 1024 * 1024      # QoS 1, 2: what paho is given to keep while the broker is
AWAY_MESSAGES = 8000             # away (mqtt_pub.MAX_QUEUED_MESSAGES in all: the rest is for
                                 # signals, the state and answers)
BATCH_MAX = 1000
TICK_S = 0.05
RESULT_TIMEOUT_S = 10.0          # a command's answer waits at most this long for results
HELD_MAX = 500                   # commands waiting for the databases' reading, at most
STOPPED = "the bus is not running"   # a command answered "stopped" after the bus's stop
STATE_CHECK_S = 1.0
NOTHING = ((0x1FFFFFFF, 0xFFFFFFFF),)   # a filter no frame matches


# ---------------------------------------------------------------------------- formats
def frame_dict(f: Frame) -> dict[str, Any]:
    """A frame as the REST API writes it (CAN_SPEC 7)."""
    err = bool(f.can_id & CAN_ERR_FLAG)
    return {"seq": f.seq, "ts": str(f.ts), "hw": str(f.hw),
            "id": "err" if err else fmt_id(f.can_id), "rtr": bool(f.can_id & CAN_RTR_FLAG),
            "fd": bool(f.flags & F_FD), "brs": bool(f.flags & F_BRS),
            "esi": bool(f.flags & F_ESI), "err": err, "tx": bool(f.flags & F_TX),
            "origin": f.origin, "len": f.length, "data": f.data.hex()}


def topic_part(text: str) -> str:
    """A database name as one topic level: '/', '+', '#' and control characters become
    '_' (a name from a file must not add levels or wildcards)."""
    out = "".join("_" if c in "/+#" or ord(c) < 0x20 or c == "\x7f" else c for c in text)
    return out[:200] or "_"


def number_text(v: Any) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        return "nan" if math.isnan(v) else f"{v:.12g}"
    return str(v)


def value_payload(fmt: str, sig: SignalDef, raw: Any, value: Any, ts_ns: int) -> bytes:
    if fmt != "json":
        return number_text(value).encode()
    text = sig.choices.get(int(raw)) if sig.choices and not sig.is_float else None
    return json.dumps({"value": json_number(value), "raw": json_number(raw), "unit": sig.unit,
                       "text": text, "ts": ts_ns // 1_000_000}, separators=(",", ":")).encode()


class CommandError(ValueError):
    """A command that can't be used (str: why, English)."""


def _digits(v: Any) -> bool:
    """Whether a command's id or data is a whole number (taken as the text of its digits)."""
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def has_number(item: Any) -> bool:
    """Whether a frame by identifier has its id or data as a number instead of text."""
    return isinstance(item, dict) and "message" not in item and (
        _digits(item.get("id")) or _digits(item.get("data")))


def parse_frame(item: Any, signals: Optional[BusSignals], ref: int) -> TxRequest:
    """One frame of a command (see the module's text). CommandError."""
    if not isinstance(item, dict):
        raise CommandError("a frame is a JSON object")
    if "message" in item:
        if signals is None or not len(signals.index):
            raise CommandError("this bus has no database: send frames by identifier")
        values = item.get("signals") or {}
        if not isinstance(values, dict):
            raise CommandError("signals is an object of signal names and values")
        try:
            return signals.encode(str(item["message"]), values,
                                  base=str(item.get("base") or "start"), ref=ref)
        except SignalsError as e:
            raise CommandError(e.detail) from None
    raw_id, raw_data = item.get("id", ""), item.get("data")
    # (3.12.0 took numbers by their digits, a data of 0 as none: senders rely on it)
    if _digits(raw_id):
        raw_id = str(raw_id)
    if _digits(raw_data):
        raw_data = str(raw_data or "")
    if not isinstance(raw_id, str):
        raise CommandError('id is text: "123" (hex), or "18DAF110x" for a 29-bit one')
    if raw_data is not None and not isinstance(raw_data, str):
        raise CommandError('data is hex text: "0102"')
    for key in ("rtr", "fd", "brs"):
        if item.get(key) is not None and not isinstance(item[key], bool):
            raise CommandError(f"{key} is true or false")
    try:
        can_id = parse_id(raw_id)
    except ValueError as e:
        raise CommandError(str(e)) from None
    try:
        data = hex_bytes(raw_data or "")
    except ConfigError as e:
        raise CommandError(str(e)) from None
    flags = (F_FD if item.get("fd") else 0) | (F_BRS if item.get("brs") else 0)
    length = len(data)
    if item.get("rtr"):
        can_id |= CAN_RTR_FLAG
        n = item.get("len", 0)
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 8 or data:
            raise CommandError("a remote frame has no data, and a len of 0 to 8")
        length = n
    return TxRequest(ref, can_id, flags, length, data, 0, 0)


def parse_command(payload: bytes) -> tuple[Any, list[Any], bool]:
    """(the command's ref, its frames as JSON, whether it is a single frame). CommandError."""
    if len(payload) > CMD_MAX_BYTES:
        raise CommandError(f"too large: {len(payload)} bytes (at most {CMD_MAX_BYTES})")
    try:
        doc = json.loads(payload.decode("utf-8"))
    except ValueError:
        raise CommandError("not JSON (a frame is {\"id\": \"123\", \"data\": \"0102\"})") from None
    ref: Any = None
    single = False
    if isinstance(doc, dict) and "frames" in doc:
        ref, items = doc.get("ref"), doc["frames"]
        if not isinstance(items, list):
            raise CommandError("frames is a list")
    elif isinstance(doc, dict):
        ref, items, single = doc.get("ref"), [doc], True
    elif isinstance(doc, list):
        items = doc
    else:
        raise CommandError("a command is a JSON object or a list of them")
    if not items or len(items) > CMD_MAX_FRAMES:
        raise CommandError(f"a command has 1 to {CMD_MAX_FRAMES} frames")
    if ref is not None and not isinstance(ref, (str, int, float, bool)):
        ref = None
    return ref, items, single


def names_message(payload: bytes) -> bool:
    """Whether a command names a message (it needs the databases); False for one that
    can't be read (refused as it comes)."""
    try:
        _ref, items, _single = parse_command(payload)
    except CommandError:
        return False
    return any(isinstance(item, dict) and "message" in item for item in items)


# ---------------------------------------------------------------------------- Sparkplug B
def metric_type(sig: SignalDef) -> int:
    """The Sparkplug datatype of a signal: Boolean (an unscaled bit), Int64 / UInt64
    (whole numbers), Double."""
    from ..engine.sparkplug import DataType
    whole = (not sig.is_float and float(sig.scale).is_integer()
             and float(sig.offset).is_integer())
    if whole and sig.length == 1 and not sig.signed and sig.scale == 1 and sig.offset == 0:
        return DataType.Boolean
    if whole:
        big = not sig.signed and sig.length == 64 and sig.scale > 0 and sig.offset >= 0
        return DataType.UInt64 if big else DataType.Int64
    return DataType.Double


def metric_value(datatype: int, value: Any) -> Any:
    from ..engine.sparkplug import DataType
    if datatype == DataType.Boolean:
        return bool(value)
    if datatype in (DataType.Int64, DataType.UInt64):
        return int(value)
    return float(value)


def _node_spec(bridge: CanMqttBridge) -> Any:
    """What SparkplugNode reads of a mapping, of the bridge's bus."""
    mq = bridge.cfg
    return SimpleNamespace(mqtt=mq, name=bridge.hub.bus.label(),
                           modbus_poll=SimpleNamespace(points=[]),
                           network=SimpleNamespace(read_only=not mq.commands))


def _node_class() -> Any:
    """CanSparkplugNode, made when first needed (engine.sparkplug_node imports the
    mapping config)."""
    from ..engine import sparkplug
    from ..engine.mqtt_pub import MqttPublisher
    from ..engine.sparkplug_node import CMD_MAX_BYTES as DCMD_MAX_BYTES
    from ..engine.sparkplug_node import SparkplugNode, _changed, _listed, _now_ms

    class CanSparkplugNode(SparkplugNode):
        """SparkplugNode with the messages of the bus's databases as devices and their
        signals as metrics (metric keys "<device>/<signal>")."""

        def __init__(self, bridge: CanMqttBridge, first: Any = None) -> None:
            super().__init__(_node_spec(bridge), bridge.say, lambda *a, **k: None,
                             state_dir=bridge.state_dir or None, first=first)
            self.bridge = bridge
            self.points: dict[str, tuple[MessageDef, SignalDef, int]] = {}
            self.devices: dict[str, list[str]] = {}
            self.message_device: dict[str, str] = {}
            self.index: Optional[SignalIndex] = None   # the databases of the devices

        def take_index(self, index: SignalIndex) -> None:
            """The devices of the databases `index` (on the event loop), unless they are
            those already or the bus decodes with newer ones meanwhile (those come too)."""
            sig = self.bridge.signals
            if index is self.index or (sig is not None and index is not sig.index):
                return
            self.index = index
            self.set_messages(index.messages())

        def set_messages(self, messages: list[MessageDef]) -> None:
            """The devices from the databases (on the event loop); born already: the
            births again, with the new devices."""
            points: dict[str, tuple[MessageDef, SignalDef, int]] = {}
            devices: dict[str, list[str]] = {}
            names: dict[str, str] = {}
            for m in messages:
                dev = sparkplug.sanitize_id(m.name)
                if dev in devices:
                    continue
                names[m.name] = dev
                devices[dev] = []
                for sig in m.signals:
                    key = f"{dev}/{sig.name}"
                    points[key] = (m, sig, metric_type(sig))
                    devices[dev].append(key)
            self.points, self.devices, self.message_device = points, devices, names
            for key in [k for k in self.values if k not in points]:
                self.forget([key])
            if self._born and self._pub is not None:
                self.birth()

        def _metric(self, name: str, now: int) -> Any:
            _m, sig, dt = self.points[name]
            value = self.values.get(name)
            if value is None or isinstance(value, float) and not math.isfinite(value):
                return sparkplug.Metric(name=sig.name, datatype=dt, is_null=True, timestamp=now)
            return sparkplug.Metric(name=sig.name, datatype=dt, value=metric_value(dt, value),
                                    timestamp=self.stamps.get(name, now))

        def update(self, values: dict, stamps: Optional[dict] = None, force: Any = ()) -> None:
            now = _now_ms()
            changed = set()
            for key, v in values.items():
                if key not in self.points:
                    continue
                if _changed(self.values.get(key), v) or key in force:
                    changed.add(key)
                    self.values[key] = v
                self.stamps[key] = (stamps or {}).get(key, now)
            if not self._born:
                return
            for dev, keys in self.devices.items():
                metrics = [self._metric(k, now) for k in keys if k in changed]
                if metrics:
                    self.seq = sparkplug.next_seq(self.seq)
                    self._publish(self.topic("DDATA", dev), metrics)

        def on_device_command(self, topic: str, payload: bytes) -> None:
            dev = topic.rsplit("/", 1)[-1]
            keys = self.devices.get(dev)
            if not keys:
                self._note("DCMD unknown", f"Sparkplug DCMD for an unknown device {dev[:60]!r} "
                           "ignored")
                return
            cmd = self._decode("DCMD", dev, payload, len(keys))
            if cmd is None:
                return
            ignored, nulls, values = [], [], {}
            msg = self.points[keys[0]][0]
            for m in cmd.metrics:
                key = f"{dev}/{m.name}"
                point = self.points.get(key)
                if point is None:
                    ignored.append(m.name)
                    continue
                if m.is_null:
                    nulls.append(m.name)
                    continue
                value = m.value
                if isinstance(value, bool):
                    value = int(value)
                elif (not m.datatype and isinstance(value, int) and point[1].signed
                      and value > 0x7FFFFFFFFFFFFFFF):
                    value -= 1 << 64   # (no datatype: the unsigned wire field)
                values[m.name] = value
            if ignored:
                self._note(f"DCMD ignored {dev}", f"Sparkplug DCMD for {_listed(dev, ignored)} "
                           "ignored (no such signal)")
            if nulls:
                self._note(f"DCMD null {dev}", f"Sparkplug DCMD for {_listed(dev, nulls)} "
                           "ignored: null, no value to send")
            if values:
                self.bridge.device_command(self, dev, msg, values)

        def on_device_command_in_turn(self, topic: str, payload: bytes) -> None:
            """A DCMD as it comes (the event loop): its device is a message, so it waits
            while the databases are read, in turn with the bus's other commands
            (CanMqttBridge.in_turn); then handled with the devices of those in use. One
            too large to be read is ignored (logged) as it comes, never held."""
            if len(payload) > DCMD_MAX_BYTES:
                self._decode("DCMD", topic.rsplit("/", 1)[-1], payload, 0)   # (noted)
                return

            def handle() -> None:
                sig = self.bridge.signals
                if sig is not None:
                    self.take_index(sig.index)
                self.on_device_command(topic, payload)

            def refuse() -> None:
                dev = topic.rsplit("/", 1)[-1]
                self._note("DCMD held", f"Sparkplug DCMD for {dev[:60]!r} refused: {HELD_MAX} "
                           "commands wait already for the CAN bus's databases to be read")
            self.bridge.in_turn(True, handle, refuse)

        def publisher_with(self, extra: dict[str, Callable[[str, bytes], None]],
                           on_connect: Callable[[], None]) -> MqttPublisher:
            dcmd = "/".join((sparkplug.TOPIC_NAMESPACE, self.group, "DCMD", self.node, "+"))
            subscriptions = {self.topic("NCMD"): self.on_node_command,
                             dcmd: self.on_device_command_in_turn, **extra}
            state_topics: tuple[str, ...] = ()
            if self.primary_host:
                state_topics = (sparkplug.state_topic(self.primary_host),
                                f"STATE/{self.primary_host}")
                subscriptions.update(dict.fromkeys(state_topics, self.on_host_state))

            def connected() -> None:
                self.birth()
                on_connect()
            self._pub = MqttPublisher(self.mapping.mqtt, logger=self._log, will=self._will,
                                      birth=False, on_connect=connected, accept_retained=False,
                                      subscriptions=subscriptions, state_topics=state_topics,
                                      clean=True, on_link=self._on_link)
            self._log(f"Sparkplug B edge node {self.group}/{self.node}: "
                      f"{len(self.devices)} device(s), {len(self.points)} metrics")
            return self._pub

    return CanSparkplugNode


# ---------------------------------------------------------------------------- the bridge
class _Command:
    __slots__ = ("ref", "single", "results", "waiting", "deadline", "done")

    def __init__(self, ref: Any, single: bool, n: int) -> None:
        self.ref = ref
        self.single = single
        self.results: list[Optional[dict[str, Any]]] = [None] * n
        self.waiting = n
        self.deadline = time.monotonic() + RESULT_TIMEOUT_S
        self.done = False


class CanMqttBridge:
    """The MQTT side of one bus (see the module's text). start() and stop() on the event
    loop; the frames and the signal values are published from a thread of its own.
    `state_dir`: where the Sparkplug bdSeq is kept (default the hub's folder)."""

    def __init__(self, hub: CanHub, bus: Optional[CanBusConfig] = None, *,
                 signals: Optional[BusSignals] = None, log: Optional[logging.Logger] = None,
                 state_dir: Optional[str] = None,
                 publisher_factory: Optional[Callable[..., Any]] = None) -> None:
        self.hub = hub
        self.bus = bus or hub.bus
        self.cfg = self.bus.mqtt
        self.signals = signals
        self.log = log or hub.log
        self.state_dir = hub.data_dir if state_dir is None else state_dir
        self._factory = publisher_factory
        base = self.cfg.base_topic.strip().rstrip("/")
        self.base = base
        self.sparkplug = self.cfg.payload_format == "sparkplug_b"
        try:
            self._ranges = allow_ids_ranges(self.cfg.frame_ids)
        except ConfigError:
            self._ranges = [(-1, -1)]    # (a stored list this release can't read: none)
        self.pub: Any = None
        self.node: Any = None
        self.session: Optional[Session] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._frames: deque[list[Frame]] = deque()
        self._queued = 0
        self._batch: list[dict[str, Any]] = []
        self._batch_t = 0.0
        self._pending: dict[str, _Update] = {}         # message -> the latest of each signal
        self._published: dict[str, float] = {}         # message -> when it was published
        self._sent_values: dict[tuple[str, str], Any] = {}
        self._resend = False
        self._commands: dict[int, tuple[_Command, int]] = {}
        # commands waiting for the databases' reading or for those before them, in the
        # order they came (the event loop): (by when they go on at the latest, whether
        # they need the databases, the handler); one task hands them on (in_turn)
        self._held: deque[tuple[float, bool, Callable[[], None]]] = deque()
        self._holder: Optional[asyncio.Task[None]] = None
        self._stopped_why = STOPPED   # a command answered "stopped" after the stop: why
        self._next_ref = 1
        self._status_t = 0.0
        self._status_key: Any = None
        self._state_t = 0.0
        self.counts = {"frames": 0, "frames_dropped": 0, "signals": 0, "commands": 0,
                       "refused": 0}
        self.error = ""
        self._number_said = False     # a command's number as id or data: said in the log

    def say(self, text: str) -> None:
        self.log.info("CAN bus %s: %s", self.hub.bus.label(), text)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> bool:
        """Connects (in the background, as a mapping's MQTT does) and starts publishing;
        False when publishing could not start (paho-mqtt missing ...: `error` says why)."""
        cfg = self.cfg
        if cfg.enabled is not True:
            return False
        self._loop = asyncio.get_running_loop()
        self._number_said = False
        extra: dict[str, Callable[[str, bytes], None]] = {}
        if self.base and cfg.commands is True:
            extra[f"{self.base}/send"] = self._on_command
        if self.sparkplug:
            from ..engine.sparkplug_node import first_bdseq
            # (it reads and writes a file: not on the event loop)
            first = await asyncio.to_thread(first_bdseq, _node_spec(self), self.state_dir or None)
            self.node = _node_class()(self, first)
            if self.signals is not None:
                self.node.take_index(self.signals.index)
            self.pub = self.node.publisher_with(extra, self._on_connect)
        else:
            from ..engine.mqtt_pub import MqttPublisher
            factory = self._factory or MqttPublisher
            self.pub = factory(cfg, logger=self.say, subscriptions=extra,
                               accept_retained=False, on_connect=self._on_connect)
        if not self.pub.connect():
            self.error = str(self.pub.state.get("error") or "MQTT could not start")
            self.pub = self.node = None
            return False
        frames = cfg.frames in ("json", "batch") and bool(self.base)
        self.session = self.hub.open_session(
            "mqtt", f"mqtt:{cfg.host}:{cfg.port}", "operator", f"{cfg.host}:{cfg.port}",
            cfg.commands is True, self, want_own=True, want_errors=frames,
            filters=() if frames else NOTHING)
        if self.signals is not None:
            self.signals.add_listener(self._on_updates)
            self.signals.add_index_listener(self._on_index)
            if self.node is not None:   # (a reading that ended since the node took the
                # index, before its listener was there: its devices now; else a no-op)
                self.node.take_index(self.signals.index)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name=f"can-mqtt-{self.hub.bus.label()}",
                                        daemon=True)
        self._thread.start()
        return True

    async def stop(self, why: str = "") -> None:
        """Stops publishing and disconnects (the Will / NDEATH tell the broker). `why`: what
        a command still waiting is answered (STOPPED by default: the bus stops; the bridge
        restarted for new settings, MQTT switched off: BusExtras._sync_mqtt)."""
        self._stopped_why = why or STOPPED
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            await asyncio.to_thread(thread.join, 2.0)
        if self.signals is not None:
            self.signals.remove_listener(self._on_updates)
            self.signals.remove_index_listener(self._on_index)
        s, self.session = self.session, None
        if s is not None:
            self.hub.close_session(s)
        self._stop_commands()
        self._release_held()
        node, pub = self.node, self.pub
        self.node = self.pub = None
        if node is not None:
            await node.aclose()
        elif pub is not None:
            await pub.aclose()

    def status(self) -> dict[str, Any]:
        """JSON-ready: the connection (MqttPublisher.state), the counters, the error."""
        state = dict(self.pub.state) if self.pub is not None else {
            "state": "off", "error": self.error}
        return {"enabled": self.cfg.enabled is True, "format": self.cfg.payload_format,
                "connection": state, **self.counts,
                "sparkplug": {"group": self.node.group, "node": self.node.node,
                              "bdseq": self.node.bdseq} if self.node is not None else None}

    # ------------------------------------------------------------------ from the hub
    def frames(self, batch: list[Frame]) -> None:
        """FrameSink (the reader's thread): frames for <base>/frames."""
        with self._lock:
            self._frames.append(batch)
            self._queued += len(batch)
            while self._queued > FRAME_QUEUE and self._frames:
                first = self._frames.popleft()
                self._queued -= len(first)
                self.counts["frames_dropped"] += len(first)

    def event(self, kind: str, data: dict[str, Any]) -> None:
        """FrameSink: a command's results (`tx`), the bus's state."""
        if kind == "tx":
            self._result(data)
        elif kind == "state":
            self._wake.set()

    def _on_updates(self, updates: list[SignalUpdate]) -> None:
        """The decoder's thread: the latest decoded value of each signal (a frame of a
        multiplexed message carries only the signals of one multiplexer value)."""
        if not (self.cfg.signals or self.sparkplug):
            return
        with self._lock:
            for u in updates:
                name, values = u.message.name, {}
                if len(u.values) < len(u.message.signals):
                    before = self._pending.get(name)
                    if before is not None and before.message is u.message:
                        values = before.values
                for sig, raw, value in u.values:
                    values[sig.name] = (sig, raw, value, u.ts)
                self._pending[name] = _Update(u.message, values)

    def _on_index(self, index: SignalIndex) -> None:
        """The databases were read again (the loader's thread)."""
        with self._lock:
            self._pending.clear()
            self._sent_values.clear()
        node, loop = self.node, self._loop
        if node is not None and loop is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(node.take_index, index)

    def _on_connect(self) -> None:
        """After every (re)connect (the event loop): every value and the state again."""
        self._resend = True
        self._status_key = None
        self._wake.set()

    # ------------------------------------------------------------------ the publisher thread
    def _run(self) -> None:
        self._batch_t = time.monotonic()   # (the first batch waits batch_ms too)
        while not self._stop.is_set():
            self._wake.wait(TICK_S)
            self._wake.clear()
            try:
                now = time.monotonic()
                self._publish_frames(now)
                self._publish_signals(now)
                self._publish_status(now)
                self._expire_commands(now)
            except Exception:
                self.log.exception("CAN bus %s: publishing to MQTT failed",
                                   self.hub.bus.label())
        try:
            self._publish_frames(time.monotonic(), last=True)
        except Exception:
            self.log.exception("CAN bus %s: publishing its last frames to MQTT failed",
                               self.hub.bus.label())

    def _connected(self) -> bool:
        pub = self.pub
        return pub is not None and pub.state.get("state") == "connected"

    def _backlog(self) -> bool:
        """Whether paho has not sent yet what it was handed (its public want_write())."""
        waiting = getattr(getattr(self.pub, "_client", None), "want_write", None)
        return waiting is not None and bool(waiting())

    def _unacknowledged(self) -> Optional[tuple[int, int]]:
        """QoS 1 and 2: the bytes and the number of the messages paho keeps until the broker
        has acknowledged them (it sends only some at a time, so want_write() says nothing of
        the others); None when this paho doesn't tell."""
        client = getattr(self.pub, "_client", None)
        messages = getattr(client, "_out_messages", None)
        lock = getattr(client, "_out_message_mutex", None)
        if messages is None or lock is None:
            return None
        with lock:
            return sum(len(m.payload) for m in messages.values()), len(messages)

    def _room(self, last: bool) -> tuple[int, int]:
        """The bytes and the messages of frames paho may be handed now."""
        kept = self._unacknowledged() if self.cfg.qos else None
        if kept is None:
            return (OUT_MAX, OUT_MESSAGES) if last or not self._backlog() else (0, 0)
        size, n = kept
        if last:
            return OUT_MAX, AWAY_MESSAGES - n
        if self._connected():
            return OUT_MAX - size, OUT_MESSAGES - n
        return AWAY_MAX - size, AWAY_MESSAGES - n

    def _out(self, topic: str, payload: bytes, *, retain: bool = False,
             qos: Optional[int] = None) -> bool:
        """Publishes a message; False when paho didn't take it."""
        pub = self.pub
        if pub is None:
            return False
        before = pub.state.get("dropped", 0)
        pub.publish_raw(topic, payload, qos=qos, retain=retain)
        return bool(pub.state.get("dropped", 0) == before)

    def _publish_frames(self, now: float, last: bool = False) -> None:
        """The frames that came, as many as paho has room for (_room(); the rest waits,
        frames()); while the broker is away at QoS 0 they are dropped and counted. `last`:
        the bridge stops: also the batch not full yet, and what doesn't go out now is
        counted as dropped."""
        mode = self.cfg.frames
        if mode not in ("json", "batch") or not self.base:
            return
        if not (self._frames or self._batch):
            return
        # (at the stop paho sends nothing any more that it could only keep)
        away = not self._connected() and (last or not self.cfg.qos)
        room, messages = (1, 1) if away else self._room(last)
        while room > 0 and messages > 0:
            with self._lock:
                if not self._frames:
                    break
                batch = self._frames.popleft()
                self._queued -= len(batch)
            for i, f in enumerate(batch):
                if room <= 0 or messages <= 0:
                    with self._lock:
                        self._frames.appendleft(batch[i:])
                        self._queued += len(batch) - i
                    break
                if not self._selected(f):
                    continue
                if away:
                    self.counts["frames_dropped"] += 1
                    continue
                d = frame_dict(f)
                if mode == "json":
                    payload = json.dumps(d, separators=(",", ":")).encode()
                    self._count(self._out(f"{self.base}/frames/{d['id']}", payload), 1)
                    room -= len(payload)
                    messages -= 1
                else:
                    self._batch.append(d)
                    if len(self._batch) >= BATCH_MAX:
                        room -= self._flush_batch(now, away)
                        messages -= 1
        if self._batch and room > 0 and messages > 0 and (
                last or away or now - self._batch_t >= self.cfg.batch_ms / 1000):
            self._flush_batch(now, away)
        if last:
            with self._lock:
                left = [f for b in self._frames for f in b]
                self._frames.clear()
                self._queued = 0
            self.counts["frames_dropped"] += len(self._batch) + sum(map(self._selected, left))
            self._batch = []

    def _count(self, taken: bool, n: int) -> None:
        """`n` frames handed to paho: published, or dropped when it didn't take them."""
        self.counts["frames" if taken else "frames_dropped"] += n

    def _selected(self, f: Frame) -> bool:
        """Whether mqtt.frame_ids asks for this frame (error frames always go out)."""
        return bool(f.can_id & CAN_ERR_FLAG) or not self._ranges or \
            id_allowed(self._ranges, f.can_id & ~CAN_RTR_FLAG)

    def _flush_batch(self, now: float, away: bool = False) -> int:
        """Publishes the batch (`away`: drops it); its size in bytes."""
        batch, self._batch = self._batch, []
        self._batch_t = now
        if away:
            self.counts["frames_dropped"] += len(batch)
            return 0
        payload = json.dumps(batch, separators=(",", ":")).encode()
        self._count(self._out(f"{self.base}/frames", payload), len(batch))
        return len(payload)

    def _publish_signals(self, now: float) -> None:
        plain = bool(self.cfg.signals) and bool(self.base) and not self.sparkplug
        if not (plain or self.sparkplug):
            return
        gap = max(0, self.cfg.signals_ms) / 1000
        resend, self._resend = self._resend, False
        with self._lock:
            if resend:
                self._sent_values.clear()
                self._published.clear()
            due: dict[str, Any] = {}
            for name, u in list(self._pending.items()):
                if now - self._published.get(name, -math.inf) >= gap:
                    due[name] = u
                    del self._pending[name]
                    self._published[name] = now
        if resend and self.signals is not None and plain:
            # the latest values of everything seen, not only what changes from now on
            for m in self.signals.index.messages():
                last = self._last_update(m)
                if last is not None:
                    due[m.name] = last
        if not due:
            return
        if self.sparkplug:
            self._sparkplug_values(due)
            return
        fmt, retain = self.cfg.value_format, self.cfg.retain is True
        for name, u in due.items():
            for sig, raw, value, ts in u.values.values():
                key = (name, sig.name)
                if self._sent_values.get(key, _UNSET) == value and not (
                        isinstance(value, float) and math.isnan(value)):
                    continue
                self._sent_values[key] = value
                self._out(f"{self.base}/signals/{topic_part(name)}/{topic_part(sig.name)}",
                          value_payload(fmt, sig, raw, value, ts), retain=retain)
                self.counts["signals"] += 1

    def _last_update(self, m: MessageDef) -> Optional[_Update]:
        """The latest value of each signal of `m` with the time it came, None before one."""
        rows = self.signals.latest(m.name) if self.signals is not None else []
        return _Update(m, {row[0].name: row for row in rows}) if rows else None

    def _sparkplug_values(self, due: dict[str, Any], force: tuple[str, ...] = ()) -> None:
        node, loop = self.node, self._loop
        if node is None or loop is None:
            return
        values: dict[str, Any] = {}
        stamps: dict[str, int] = {}
        for name, u in due.items():
            dev = node.message_device.get(name)
            if dev is None:
                continue
            for sig, _raw, value, ts in u.values.values():
                key = f"{dev}/{sig.name}"
                values[key] = value
                stamps[key] = ts // 1_000_000
        if values:
            self.counts["signals"] += len(values)
            with contextlib.suppress(RuntimeError):   # (the loop is closing)
                loop.call_soon_threadsafe(node.update, values, stamps, force)

    def _publish_status(self, now: float) -> None:
        if not self.cfg.status or not self.base:
            return
        if now - self._state_t < STATE_CHECK_S and self._status_key is not None:
            return    # (the state is looked at once a second; at once after a connect)
        self._state_t = now
        snap = self.hub.snapshot()
        link = snap.get("link") or {}
        key = (snap.get("state"), link.get("state"), snap.get("error"),
               (snap.get("tx") or {}).get("stuck"))
        if key == self._status_key and now - self._status_t < self.cfg.status_s:
            return
        self._status_key, self._status_t = key, now
        body = {"name": snap.get("name"), "state": snap.get("state"),
                "error": snap.get("error"),
                "link": {k: link.get(k) for k in ("state", "up", "tec", "rec")},
                "rates": snap.get("rates"), "totals": {
                    k: (snap.get("totals") or {}).get(k) for k in ("rx", "tx", "errors",
                                                                   "dropped")},
                "tx": {k: (snap.get("tx") or {}).get(k) for k in ("enabled", "stuck",
                                                                  "queued")},
                "mqtt": {"frames_dropped": self.counts["frames_dropped"]},
                "ts": int(time.time() * 1000)}
        self._out(f"{self.base}/bus", json.dumps(body, separators=(",", ":")).encode(),
                  retain=True)

    # ------------------------------------------------------------------ commands
    def in_turn(self, needs: bool, handle: Callable[[], None],
                refuse: Callable[[], None]) -> None:
        """A command as it comes (the event loop): handled now; or, when it `needs` the
        databases while they are being read, or when commands wait already, once those
        before it are handled and, if it needs them, their reading has ended (at most
        signals.LOAD_WAIT_S after it came; then as usual, refused as before when no
        database is attached or its reading failed). `refuse`: HELD_MAX wait already."""
        sig = self.signals
        if not self._held and (not needs or sig is None or not sig.reading
                               or self._stop.is_set()):
            handle()
            return
        if len(self._held) >= HELD_MAX:
            refuse()
            return
        loop = asyncio.get_running_loop()
        self._held.append((loop.time() + can_signals.LOAD_WAIT_S, needs, handle))
        if self._holder is None and not self._stop.is_set():
            self._holder = loop.create_task(self._hand_on())

    async def _hand_on(self) -> None:
        """Hands the waiting commands on in order (one task at a time): one that needs the
        databases once their reading has ended or its time is up, the others right after
        it, one per step of the event loop (in_turn queues what comes meanwhile behind)."""
        loop = asyncio.get_running_loop()
        try:
            while self._held:
                by, needs, handle = self._held[0]
                sig, left = self.signals, by - loop.time()
                if needs and sig is not None and sig.reading and left > 0 \
                        and await sig.loaded(left):
                    continue    # (read: look again, another reading may have begun)
                self._held.popleft()
                self._handle(handle)
                await asyncio.sleep(0)   # (the loop's other work between two: hundreds
                # handed on at the end of a reading would hold it for seconds)
        finally:
            if self._holder is asyncio.current_task():
                self._holder = None

    def _release_held(self) -> None:
        """At the stop: the commands still waiting are handled at once (the session is
        closed: a command is answered "stopped")."""
        holder, self._holder = self._holder, None
        if holder is not None:
            holder.cancel()
        while self._held:
            self._handle(self._held.popleft()[2])

    def _handle(self, handle: Callable[[], None]) -> None:
        try:
            handle()
        except Exception:
            self.log.exception("CAN bus %s: an MQTT command failed", self.hub.bus.label())

    def _on_command(self, topic: str, payload: bytes) -> None:
        """<base>/send (the event loop): in turn (one that names a message waits while the
        databases are read). One too large to be read is refused as it comes, never held."""
        if len(payload) > CMD_MAX_BYTES:
            self._command(topic, payload)   # (answered: too large)
            return
        sig = self.signals
        needs = sig is not None and (sig.reading or bool(self._held)) and names_message(payload)
        self.in_turn(needs, lambda: self._command(topic, payload),
                     lambda: self._refuse_held(topic, payload))

    def _refuse_held(self, topic: str, payload: bytes) -> None:
        self.counts["commands"] += 1
        self.counts["refused"] += 1
        try:
            ref = parse_command(payload)[0]
        except CommandError:
            ref = None
        self._reply(topic + "/result", {"ref": ref, "ok": False, "error": (
            f"{HELD_MAX} commands wait already for the bus's databases to be read")})

    def _command(self, topic: str, payload: bytes) -> None:
        """A command on <base>/send, handled."""
        self.counts["commands"] += 1
        result = topic + "/result"
        try:
            ref, items, single = parse_command(payload)
        except CommandError as e:
            self.counts["refused"] += 1
            self._reply(result, {"ref": None, "ok": False, "error": str(e)})
            return
        cmd = _Command(ref, single, len(items))
        reqs: list[TxRequest] = []
        index: list[int] = []
        for i, item in enumerate(items):
            with self._lock:
                tx_ref = self._next_ref
                self._next_ref = self._next_ref % 0x7FFFFFFF + 1
            try:
                req = parse_frame(item, self.signals, tx_ref)
            except CommandError as e:
                cmd.results[i] = {"result": "bad-request", "error": str(e)}
                cmd.waiting -= 1
                continue
            if not self._number_said and has_number(item):
                self._number_said = True
                self.say(f"a command on {topic} has its id or data as a number: its digits are "
                         'read as hex (123 is 0x123). The documented form is text: '
                         '{"id": "123", "data": "0102"}')
            own = item.get("ref") if isinstance(item, dict) else None
            if own is not None and isinstance(own, (str, int, float, bool)):
                cmd.results[i] = {"ref": own}
            reqs.append(req)
            index.append(i)
        with self._lock:     # (before the submit: a refusal's `tx` event comes at once)
            for req, i in zip(reqs, index, strict=True):
                self._commands[req.ref] = (cmd, i)
        s = self.session
        if reqs and s is not None:
            self.hub.submit(s, reqs)      # (every request gets its `tx` event)
        elif reqs:
            with self._lock:
                for req, i in zip(reqs, index, strict=True):
                    self._commands.pop(req.ref, None)
                    cmd.results[i] = {"result": "stopped", "error": self._stopped_why}
                    cmd.waiting -= 1
        self._maybe_answer(cmd, result)

    def _result(self, data: dict[str, Any]) -> None:
        with self._lock:
            found = self._commands.pop(int(data.get("ref") or 0), None)
            if found is None:
                return
            cmd, i = found
            out = dict(cmd.results[i] or {})
            out["result"] = data.get("result")
            if data.get("result") == "sent":
                out["seq"], out["ts"] = data.get("seq"), str(data.get("ts"))
            if data.get("error"):
                out["error"] = data["error"]
            cmd.results[i] = out
            cmd.waiting -= 1
        self._maybe_answer(cmd, f"{self.base}/send/result")

    def _maybe_answer(self, cmd: _Command, topic: str, late: bool = False) -> None:
        with self._lock:
            if cmd.done or (cmd.waiting > 0 and not late):
                return
            cmd.done = True
            results = [r or {"result": "pending"} for r in cmd.results]
        ok = all(r.get("result") == "sent" for r in results)
        if not ok:
            self.counts["refused"] += 1
        if cmd.single:
            body = {**results[0], "ok": ok}
            if cmd.ref is not None:
                body["ref"] = cmd.ref
        else:
            body = {"ref": cmd.ref, "ok": ok, "results": results}
        self._reply(topic, body)

    def _reply(self, topic: str, body: dict[str, Any]) -> None:
        qos = max(self.cfg.qos if isinstance(self.cfg.qos, int) else 0, 1)
        self._out(topic, json.dumps(body, separators=(",", ":")).encode(), qos=qos)

    def _stop_commands(self) -> None:
        """At the stop: the commands whose frames have no result yet are answered (closing
        the session dropped those frames)."""
        with self._lock:
            open_, self._commands = list(self._commands.values()), {}
            cmds: list[_Command] = []
            for cmd, i in open_:
                cmd.results[i] = {**(cmd.results[i] or {}), "result": "stopped",
                                  "error": self._stopped_why}
                cmd.waiting -= 1
                if cmd not in cmds:
                    cmds.append(cmd)
        for cmd in cmds:
            self._maybe_answer(cmd, f"{self.base}/send/result")

    def _expire_commands(self, now: float) -> None:
        late: list[_Command] = []
        with self._lock:
            for ref, (cmd, _i) in list(self._commands.items()):
                if now >= cmd.deadline:
                    del self._commands[ref]
                    if cmd not in late:
                        late.append(cmd)
        for cmd in late:
            self._maybe_answer(cmd, f"{self.base}/send/result", late=True)

    # ------------------------------------------------------------------ Sparkplug DCMD
    def device_command(self, node: Any, dev: str, msg: MessageDef,
                       values: dict[str, Any]) -> None:
        """A DCMD's values for `msg` (the event loop): sent with mqtt.commands, else
        refused; either way what the bus has (or got) is reported back in a DDATA."""
        keys = tuple(f"{dev}/{name}" for name in values)
        s = self.session
        if self.cfg.commands is not True or s is None or self.signals is None:
            why = ("MQTT commands are off for this CAN bus (mqtt.commands)"
                   if self.cfg.commands is not True or self.signals is None
                   else self._stopped_why)   # (stopping: a DCMD that waited)
            node._note(f"DCMD refused {dev}", f"Sparkplug DCMD for {dev} refused: {why}")
            self._read_back(msg, keys)
            return
        try:
            req = self.signals.encode(msg, values, base="last", ref=0)
        except SignalsError as e:
            node._note(f"DCMD bad {dev}", f"Sparkplug DCMD for {dev} refused: {e.detail}")
            self._read_back(msg, keys)
            return
        code = self.hub.submit(s, [req])[0]
        if code != "queued":
            node._note(f"DCMD refused {dev}", f"Sparkplug DCMD for {dev} refused: {code}")
            self._read_back(msg, keys)
            return
        # what was sent goes back as it is (its echo is decoded later, maybe unchanged)
        now = time.time_ns()
        self._sparkplug_values({msg.name: _Update(msg, {
            sig.name: (sig, raw, value, now) for sig, raw, value in unpack(msg, req.data)})}, keys)

    def _read_back(self, msg: MessageDef, keys: tuple[str, ...]) -> None:
        u = self._last_update(msg)
        if u is not None:
            self._sparkplug_values({msg.name: u}, keys)


class _Update:
    """What _publish_signals publishes of a message: signal name -> (signal, raw value,
    physical value, time in ns)."""
    __slots__ = ("message", "values")

    def __init__(self, message: MessageDef, values: dict[str, Any]) -> None:
        self.message = message
        self.values = values


_UNSET = object()
