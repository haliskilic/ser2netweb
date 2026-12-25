"""Home Assistant's MQTT discovery for a mapping's plain MQTT topics (mqtt.ha_discovery, off
by default): the devices and entities appear there by themselves.

What is sent (https://www.home-assistant.io/integrations/mqtt/, "Device discovery payload"):
one retained JSON message per device on <prefix>/device/<object id>/config,

  * the mapping: whether its MQTT connection is up (<base_topic>/status) and, for serial
    lines, the last line;
  * each Modbus unit with points, "via" the mapping's device: whether it answers
    (<base_topic>/unit<N>/status, published along with discovery) and its points: a sensor
    or binary sensor; a writable one (never on a read-only mapping) a switch, a select (its
    ``allowed`` values) or a number (its ``min`` / ``max``, else its type's range).

The entities are unavailable while the mapping is not connected or their unit is offline.
Every id is made of the instance's id, the mapping's id, the unit and the point's name: the
mapping's name is only shown, a renamed point is another entity. messages() makes them,
without any input or output of its own.

HaDiscovery sends them for a runner: after each connect, and some seconds after Home
Assistant says on <prefix>/status that it has started. What was published is kept in the
data folder (STATE_FILE), so that what is no longer wanted is taken back: a component by a
message with nothing but its platform, then one without it; a device (a unit without
points, discovery switched off, a deleted mapping, another broker or prefix) by an empty
retained message. A broker that is away then gets it when a mapping of this instance connects
to it again, unless the mapping still wants that topic at another broker: the two may be one
broker under two names. No round of messages is handed to paho while the last one waits for the
broker's answer, so a broker that takes and drops the connection gets no growing backlog. Not
with Sparkplug B, which describes itself.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import math
import os
import random
import re
import threading
from typing import Any, Callable, Optional

from .. import __version__
from ..config import (
    MappingConfig, ModbusPoint, ha_discovery_on, ha_prefix, ha_topic_ok, mqtt_broker,
    mqtt_unit_topics, plain_mqtt_runs, point_scale, replace_when_free,
)
from ..logtext import one_line
from . import modbus
from .mqtt_pub import MqttPublisher, acknowledged, shown

STATE_FILE = "ha-discovery.json"
QOS = 1   # (kept by paho until the broker has it)
# after Home Assistant's "online": at random within these (s), as it asks, so that many
# mappings don't answer at once
BIRTH_DELAY_S = (1.0, 5.0)
ACK_CHECK_S = 2.0        # a round that waits for the last one's answers looks again so often
STATE_MAX_CHARS = 255   # the longest state Home Assistant takes
SELECT_MAX = 50         # a point with more allowed values is a number

_BOOL_FNS = (modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS)
_INT_RANGES = {f"{sign}int{bits}": ((-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if not sign
                                    else (0, (1 << bits) - 1))
               for sign in ("", "u") for bits in (16, 32, 64)}
_FLOAT_MAX = 3.4028234e38   # (a float64 point too: more than any register value in use)
_MIN_STEP = 0.001           # the finest a number entity takes

Payloads = dict[str, dict[str, Any]]          # discovery topic -> message
Topics = dict[str, dict[str, str]]            # discovery topic -> {component id: platform}


def _slug(text: str) -> str:
    """`text` as part of an id ([a-zA-Z0-9_-] only): itself when it is one, else what is left
    of it with a hash of the whole, so that two names never give the same."""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", text):
        return text
    left = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")[:40]
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:10]
    return f"{left}_{digest}" if left else digest


def _number(value: Any) -> str:
    """A number as a command and an option write it: 10, 0.5."""
    return str(int(value)) if float(value).is_integer() and abs(value) < 1e15 else repr(value)


def _finite(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _platform(p: ModbusPoint, read_only: bool) -> str:
    """Which kind of entity a point is ("": none: a write-only point that nobody may write)."""
    switchlike = p.fn in _BOOL_FNS
    is_bool = switchlike or p.dtype == "bool"
    writable = (p.writable is True and not read_only
                and p.fn in (modbus.READ_COILS, modbus.READ_HOLDING)
                and not (p.fn == modbus.READ_HOLDING and p.dtype not in modbus.DTYPES))
    if writable and switchlike:
        return "switch"
    if writable and not is_bool:
        if _allowed(p):
            return "select"
        low, high = _limits(p)
        if low < high:
            return "number"
    if p.poll is False or p.unit == modbus.BROADCAST:
        return ""
    return "binary_sensor" if is_bool else "sensor"


def _allowed(p: ModbusPoint) -> list[Any]:
    """The values of a select, or [] (none, unusable ones, too many for a list)."""
    values = p.allowed if isinstance(p.allowed, list) else []
    if not values or len(values) > SELECT_MAX or not all(map(_finite, values)):
        return []
    return list({_number(v): v for v in values}.values())


def _limits(p: ModbusPoint) -> tuple[float, float]:
    """The lowest and highest value a number entity offers: what the type holds, scaled,
    within the point's own min and max."""
    low, high = _INT_RANGES.get(p.dtype, (-_FLOAT_MAX, _FLOAT_MAX))
    scale = point_scale(p) or 1.0
    if p.dtype in _INT_RANGES:
        low, high = sorted((low * scale, high * scale))
    if p.min is not None and _finite(p.min):
        low = max(low, p.min)
    if p.max is not None and _finite(p.max):
        high = min(high, p.max)
    return low, high


def _decimals(p: ModbusPoint) -> Optional[int]:
    """How many decimals a scaled whole number has (0.1: 1), or None when that isn't clear."""
    scale = point_scale(p) or 1.0
    if p.dtype not in _INT_RANGES or float(scale).is_integer():
        return None
    text = f"{abs(scale):.7f}".rstrip("0")
    digits = len(text.partition(".")[2])
    return digits if 0 < digits <= 6 else None


def _select_template(options: list[Any], source: str) -> str:
    """The option a read value is: by comparison, as a scaled value may read 0.30000000000000004
    for 0.3; none of them: unknown."""
    out = "{%% set v = %s | float(none) %%}{%% if v is none %%}None" % source
    for value in options:
        near = max(abs(value) * 1e-6, 1e-9)
        out += "{%% elif (v - (%r)) | abs < %r %%}%s" % (float(value), near, _number(value))
    return out + "{% else %}None{% endif %}"


def _value_template(p: ModbusPoint, platform: str, as_json: bool) -> str:
    source = "value_json.value" if as_json else "value"
    if platform == "select":
        return _select_template(_allowed(p), source)
    if platform in ("switch", "binary_sensor"):
        # (JSON: true / false, null when the read failed; text: 1 / 0 as it is)
        return ("{{ none if value_json.value is none else (1 if value_json.value else 0) }}"
                if as_json else "")
    if p.dtype == "string":
        return "{{ (%s | string)[:%d] }}" % (source, STATE_MAX_CHARS)
    # (as text, a float may be "nan" or "inf", which no numeric entity takes)
    return "{{ value_json.value }}" if as_json else "{{ value if is_number(value) else none }}"


def _point_component(p: ModbusPoint, platform: str, base: str, as_json: bool,
                     availability: dict[str, Any]) -> dict[str, Any]:
    c: dict[str, Any] = {"platform": platform, "name": p.name, **availability}
    topic = f"{base}/{p.name}"
    if p.poll is not False and p.unit != modbus.BROADCAST:   # (else: written, never read)
        c["state_topic"] = topic
        if template := _value_template(p, platform, as_json):
            c["value_template"] = template
    if platform in ("switch", "binary_sensor"):
        c.update(payload_on="1", payload_off="0")
        if platform == "switch":
            c.update(state_on="1", state_off="0")
    elif platform == "select":
        c["options"] = [_number(v) for v in _allowed(p)]
    elif platform == "number":
        low, high = _limits(p)
        step = abs(point_scale(p) or 1.0) if p.dtype in _INT_RANGES else _MIN_STEP
        c.update(min=low, max=high, step=max(step, _MIN_STEP), mode="box")
    if platform in ("switch", "select", "number"):
        c["command_topic"] = topic + "/set"
    numeric = platform == "number" or (platform == "sensor" and p.dtype != "string")
    if numeric and p.unit_of_measurement.strip():
        c["unit_of_measurement"] = p.unit_of_measurement.strip()
    if p.device_class.strip() and (numeric or platform == "binary_sensor" or (
            platform == "switch" and p.device_class.strip() in ("outlet", "switch"))):
        c["device_class"] = p.device_class.strip()
    if platform == "sensor" and numeric:
        if p.state_class.strip():
            c["state_class"] = p.state_class.strip()
        if (digits := _decimals(p)) is not None:
            c["suggested_display_precision"] = digits
    return c


def messages(m: MappingConfig, instance: str = "") -> Payloads:
    """The discovery messages of a mapping, by topic; {} when it has none (ha_discovery_on)."""
    if not ha_discovery_on(m):
        return {}
    base, prefix = str(m.mqtt.base_topic).rstrip("/"), ha_prefix(m.mqtt)
    node = f"{_slug(instance or 'ser2netweb')}_{_slug(str(m.id))}"
    qos = m.mqtt.qos if m.mqtt.qos in (0, 1, 2) else 0
    origin = {"name": "ser2netweb", "sw_version": __version__,
              "support_url": "https://github.com/haliskilic/ser2netweb"}
    link = {"topic": f"{base}/status"}   # (online / offline, Home Assistant's own defaults)
    out: Payloads = {}

    def add(object_id: str, device: dict[str, Any], components: dict[str, dict]) -> None:
        for key, c in components.items():
            c["unique_id"] = f"{object_id}_{key}"
        out[f"{prefix}/device/{object_id}/config"] = {
            "device": {"identifiers": [object_id], **device}, "origin": origin, "qos": qos,
            "components": components}

    def state(topic: str) -> dict[str, Any]:   # (without a name: the device class's, translated)
        return {"platform": "binary_sensor", "device_class": "connectivity",
                "entity_category": "diagnostic", "state_topic": topic, "payload_on": "online",
                "payload_off": "offline"}
    # (never unavailable itself: it says that the others are)
    own: dict[str, dict] = {"status": state(f"{base}/status")}
    is_modbus = m.network.protocol == "modbus"
    if not is_modbus:
        own["line"] = {"platform": "sensor", "name": "Last line", "state_topic": base,
                       "value_template": "{{ value[:%d] }}" % STATE_MAX_CHARS,
                       "availability": [link]}
    name = one_line(m.name)
    add(node, {"name": name, "manufacturer": "ser2netweb",
               "model": "Modbus gateway" if is_modbus else "Serial port",
               "sw_version": __version__}, own)
    if not is_modbus:
        return out
    units: dict[int, list[ModbusPoint]] = {}
    for p in m.modbus_poll.points:
        if ha_topic_ok(p.name):   # (one that isn't: Home Assistant would refuse the unit's
            units.setdefault(p.unit, []).append(p)   # whole message; see unfit_points)
    for unit, points in units.items():
        # (a unit without a polled point has no state)
        polled = unit != modbus.BROADCAST and any(p.poll is not False for p in points)
        unit_topic = f"{base}/unit{unit}/status"
        availability = {"availability": [link] + ([{"topic": unit_topic}] if polled else []),
                        "availability_mode": "all"}
        components: dict[str, dict] = {}
        for p in points:
            if platform := _platform(p, m.network.read_only):
                # (the platform is part of the id: one that changes is another component)
                components[f"{platform}_{_slug(p.name)}"] = _point_component(
                    p, platform, base, m.mqtt.value_format == "json", availability)
        if polled:
            components["unit_status"] = {**state(unit_topic), "availability": [link]}
        if components:
            add(f"{node}_u{unit}", {
                "name": f"{name} unit {unit}", "model": f"Modbus unit {unit}",
                "via_device": node}, components)
    return out


def unfit_points(m: MappingConfig) -> list[str]:
    """The points left out of the messages: their name, which is part of their topic, has a
    character Home Assistant takes in no topic (a line break)."""
    return [p.name for p in m.modbus_poll.points if not ha_topic_ok(p.name)] \
        if ha_discovery_on(m) and m.network.protocol == "modbus" else []


def _topics(payloads: Payloads) -> Topics:
    return {t: {key: c["platform"] for key, c in d["components"].items()}
            for t, d in payloads.items()}


# ---------------------------------------------------------------- what was published
# {broker: {mapping id: {topic: {component id: platform}}}}
_lock = threading.Lock()


def load(path: str) -> dict[str, dict[str, Topics]]:
    """What STATE_FILE holds; what makes no sense in it is left out. Raises OSError for one
    that can't be read."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError):
        return {}

    def table(value: Any) -> dict[str, Any]:
        return {k: v for k, v in value.items() if isinstance(v, dict)} \
            if isinstance(value, dict) else {}
    return {broker: {mid: {t: {k: p for k, p in c.items() if isinstance(p, str)}
                           for t, c in table(topics).items()}
                     for mid, topics in table(mappings).items()}
            for broker, mappings in table(data).items()}


def _change(path: str, broker: str, gone: dict[str, list[str]], put: dict[str, Topics]) -> None:
    """Store what was done on `broker`: by mapping, the topics taken back and those published.
    Only these change: other mappings' runners write the file too."""
    with _lock:
        data = load(path)
        before = json.dumps(data, sort_keys=True)
        mappings = data.setdefault(broker, {})
        for mid, names in gone.items():
            mappings[mid] = {t: c for t, c in mappings.get(mid, {}).items() if t not in names}
        for mid, topics in put.items():
            mappings.setdefault(mid, {}).update(topics)
        for mid in [mid for mid, topics in mappings.items() if not topics]:
            del mappings[mid]
        if not mappings:
            del data[broker]
        text = json.dumps(data, sort_keys=True)
        if text == before:
            return
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        replace_when_free(tmp, path)


class HaDiscovery:
    """One runner's discovery. ``lookup``: a mapping's configuration now, by id (None: no
    such mapping; no lookup at all: only this mapping's messages are looked after)."""

    def __init__(self, mapping: MappingConfig, log: Callable[[str], None],
                 state_dir: Optional[str] = None, instance: str = "",
                 lookup: Optional[Callable[[str], Optional[MappingConfig]]] = None) -> None:
        self.mapping, self._log, self._instance, self._lookup = mapping, log, instance, lookup
        self._path = os.path.join(state_dir, STATE_FILE) if state_dir else ""
        self.on = ha_discovery_on(mapping)
        self.status_topic = f"{ha_prefix(mapping.mqtt)}/status" if self.on else ""
        self._broker = mqtt_broker(mapping.mqtt)
        self._mqtt: Optional[MqttPublisher] = None
        self._task: Optional[asyncio.Task] = None
        self._again = False           # asked for while a round was under way
        self._later: Optional[asyncio.TimerHandle] = None
        self._sent: list[Any] = []    # paho's records of the last round's messages
        self._wait: Optional[asyncio.TimerHandle] = None   # a round waits for their answers
        self._said: Optional[int] = None    # the entities the log has named
        self._problem = ""            # the last trouble with the file (logged once)
        self._leaving = False         # retire(): this runner is replaced or deleted ...
        self._next: Optional[MappingConfig] = None   # ... by this one (None: deleted)

    def subscriptions(self) -> dict[str, Callable[[str, bytes], None]]:
        return {self.status_topic: self._on_status} if self.on else {}

    def attach(self, mqtt: MqttPublisher) -> None:
        self._mqtt = mqtt

    def connected(self) -> None:
        """After every (re)connect (MqttPublisher's on_connect)."""
        self._start()

    def _on_status(self, _topic: str, payload: bytes) -> None:
        """Home Assistant has started (or its connection came back)."""
        if payload.strip() != b"online" or self._later is not None:
            return
        self._later = asyncio.get_running_loop().call_later(
            random.uniform(*BIRTH_DELAY_S), self._birth)  # noqa: S311 (spreads the load)

    def _birth(self) -> None:
        self._later = None
        self._start()

    def _start(self) -> None:
        if self._task is not None and not self._task.done():
            self._again = True
            return
        self._sent = [info for info in self._sent if not acknowledged(info)]
        if self._sent:   # (paho sends them again itself after a reconnect)
            if self._wait is None:
                self._wait = asyncio.get_running_loop().call_later(ACK_CHECK_S, self._waited)
            return
        self._task = asyncio.get_running_loop().create_task(
            self._round(), name=f"ha-discovery:{self.mapping.name}")

    def _waited(self) -> None:
        self._wait = None
        self._start()

    async def _round(self) -> None:
        self._again = False
        try:
            await self._announce()
        except Exception as e:   # (never the end of the mapping's MQTT)
            self._log(f"error: Home Assistant discovery: {e!r}")
        if self._again and not self._leaving:
            asyncio.get_running_loop().call_soon(self._start)   # (once this task has ended)

    def _up(self) -> bool:
        return self._mqtt is not None and self._mqtt.state["state"] == "connected"

    async def _stored(self) -> dict[str, Topics]:
        """What was published on this broker, by mapping id."""
        if not self._path:
            return {}
        return (await self._io(load, self._path) or {}).get(self._broker, {})

    async def _store(self, gone: dict[str, list[str]], put: dict[str, Topics]) -> None:
        if self._path and (gone or put):
            await self._io(functools.partial(_change, self._path, self._broker, gone), put)

    async def _io(self, call: Callable[..., Any], arg: Any) -> Any:
        try:
            return await asyncio.to_thread(call, arg)
        except OSError as e:
            if str(e) != self._problem:
                self._problem = str(e)
                self._log(f"Home Assistant discovery: {STATE_FILE} can't be used ({e}): "
                          "entities that go away may stay in Home Assistant")
            return None

    def _stale(self, mapping_id: str, stored: Topics) -> list[str]:
        """The topics `stored` for a mapping that this runner has to take back: its own that
        are not wanted any more, and those of a mapping that is gone or has no connection of
        its own here now (one that has does it itself)."""
        if mapping_id == self.mapping.id:
            m: Optional[MappingConfig] = self.mapping
        elif self._lookup is None:
            return []
        else:
            m = self._lookup(mapping_id)
            if m is not None and m.enabled and plain_mqtt_runs(m) \
                    and mqtt_broker(m.mqtt) == self._broker:
                return []
        # (also what it wants at another broker: that may be this one under another name)
        wanted = messages(m, self._instance) if m is not None else {}
        return [t for t in stored if t not in wanted]

    def _send(self, topic: str, message: Optional[dict[str, Any]]) -> None:
        payload = b"" if message is None else json.dumps(
            message, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
        if self._mqtt is not None:
            info = self._mqtt.publish_raw(topic, payload, qos=QOS, retain=True)
            if info is not None:
                self._sent.append(info)

    async def _announce(self) -> None:
        stored = await self._stored()
        if not self._up() or self._leaving:
            return
        payloads = messages(self.mapping, self._instance) if self.on else {}
        gone: dict[str, list[str]] = {}
        # what is no longer wanted: this mapping's, and others' that were deleted or moved
        # away while this broker could not be reached
        for mid, topics in stored.items():
            if stale := self._stale(mid, topics):
                for topic in stale:
                    self._send(topic, None)
                gone[mid] = stale
                self._log(f"Home Assistant discovery: {len(stale)} device(s) removed")
        for topic, message in payloads.items():
            was = stored.get(self.mapping.id, {}).get(topic, {})
            if left := {k: {"platform": p} for k, p in was.items()
                        if k not in message["components"]}:
                self._send(topic, {**message, "components": {**message["components"], **left}})
            self._send(topic, message)
        if payloads:
            count = sum(len(d["components"]) for d in payloads.values())
            if count != self._said:
                self._said = count
                self._log(f"Home Assistant discovery: {len(payloads)} device(s) with {count} "
                          f"entities published under {ha_prefix(self.mapping.mqtt)}/")
                if unfit := unfit_points(self.mapping):
                    self._log("Home Assistant discovery: left out, their names have characters "
                              "it takes in no topic (a line break?): "
                              + ", ".join(shown(n) for n in unfit[:8]))
        await self._store(gone, {self.mapping.id: _topics(payloads)} if payloads else {})

    def retire(self, successor: Optional[MappingConfig]) -> None:
        """Before the runner's stop: it makes way for `successor` (None: the mapping is
        deleted). close() then takes back what the successor won't look after."""
        self._leaving, self._next = True, successor

    async def close(self) -> None:
        """At the runner's stop, while its MQTT connection is still there."""
        if self._later is not None:
            self._later.cancel()
            self._later = None
        if self._wait is not None:
            self._wait.cancel()
            self._wait = None
        task, self._task = self._task, None
        if task is not None and not task.done():
            # (a round ends by itself: a file read, then messages handed to paho)
            await asyncio.wait({task}, timeout=2.0)
            task.cancel()
        if not self._leaving or not self._up():
            return
        # (also when the successor connects here itself: its start may fail)
        new = self._next if self._next is not None \
            and mqtt_broker(self._next.mqtt) == self._broker else None
        wanted = messages(new, self._instance) if new is not None else {}
        gone = [t for t in (await self._stored()).get(self.mapping.id, {}) if t not in wanted]
        for topic in gone:
            self._send(topic, None)
        if self.on and not self.mapping.mqtt.unit_status:
            # the units' states, which were published for these messages only
            still = mqtt_unit_topics(new) if new is not None else []
            for topic in mqtt_unit_topics(self.mapping):
                if topic not in still:
                    self._send(topic, None)
        if gone:
            self._log(f"Home Assistant discovery: {len(gone)} device(s) removed")
            await self._store({self.mapping.id: gone}, {})


def retire(runner: Any, successor: Optional[MappingConfig]) -> None:
    """Tell a runner that is about to be stopped what comes after it (the supervisor)."""
    ha = getattr(runner, "ha", None)
    if isinstance(ha, HaDiscovery):
        ha.retire(successor)
