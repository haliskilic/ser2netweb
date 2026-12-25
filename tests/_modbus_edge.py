"""A Modbus gateway without sockets, for tests: its serial port an in-memory bus
(tests/modbus/test_modbus_gateway.MemoryBus), its MQTT client a stand-in that treats publish()
as paho does while the broker is away (QoS 0: refused and lost, QoS 1/2: queued)."""
from __future__ import annotations

import asyncio
import types

from tests.modbus.test_modbus_gateway import MemoryBus

from ser2netweb.config import MappingConfig
from ser2netweb.engine import modbus
from ser2netweb.engine.modbus_gateway import ModbusGatewayRunner
from ser2netweb.engine.mqtt_pub import MqttPublisher, _matches


class Client:
    def __init__(self):
        self.up, self.got, self.queue, self.retained, self.subs = False, [], [], {}, []
        self.pub = None

    def will_set(self, *a, **k):
        pass

    def subscribe(self, topic, qos=0):
        self.subs.append(topic)
        return 0, len(self.subs)

    def publish(self, topic, payload, qos=0, retain=False, **k):
        if not self.up:
            if qos:
                self.queue.append((topic, bytes(payload), qos, retain))
            return types.SimpleNamespace(rc=0 if qos else 4)
        self.got.append((topic, bytes(payload)))
        if retain:
            self.retained[topic] = bytes(payload)
        return types.SimpleNamespace(rc=0)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def connected(self):
        self.up = True
        queued, self.queue = self.queue, []
        for message in queued:
            self.publish(*message)
        self.pub.handle_connect()

    def lost(self):
        self.up = False
        self.pub.handle_disconnect("connection lost", True)

    def deliver(self, topic, payload):
        if any(_matches(s, topic) for s in self.subs):
            self.pub.handle_message(topic, payload)

    def payloads(self, topic):
        return [p for t, p in self.got if t == topic]


class Bus(MemoryBus):
    """(also what SerialLink.close() asks of an open port)"""
    transport = types.SimpleNamespace(is_closing=lambda: True, abort=lambda: None)

    def close(self):
        pass

    async def wait_closed(self):
        pass


def edge(points, answer, fmt="plain", mqtt=None, logs=None, timeout=0.3, interval=0.1):
    """(runner, bus, client): not started; the caller polls, or runs _poll_loop()."""
    m = MappingConfig.from_dict({
        "name": "edge", "kind": "net", "serial": {"port": "/dev/ttyUSB-mem", "baudrate": 115200},
        "network": {"mode": "server", "protocol": "modbus", "bind_ip": "127.0.0.1", "port": 1502},
        "options": {"modbus_response_timeout_s": timeout},
        "mqtt": dict({"enabled": True, "host": "b", "base_topic": "plant/a",
                      "payload_format": fmt}, **(mqtt or {})),
        "modbus_poll": {"interval_s": interval, "points": points}})
    m.validate()
    log = logs.append if logs is not None else (lambda _m: None)
    r = ModbusGatewayRunner(m, logger=log)
    bus = Bus(answer)
    r._link.attach(bus.reader, bus)
    c = Client()
    if fmt == "sparkplug_b":
        from ser2netweb.engine.sparkplug_node import SparkplugNode
        r._sparkplug = SparkplugNode(m, log, r._write_soon, supervision=r._supervision)
        r._mqtt = r._sparkplug.publisher()
        r._mqtt._client = c
    else:
        r._mqtt = MqttPublisher(m.mqtt, logger=log, client=c,
                                subscriptions=dict.fromkeys(r._set_points, r._on_set_message),
                                on_connect=r._broker_connected, on_link=r._supervision)
    c.pub = r._mqtt
    r.status.mqtt = r._mqtt.state
    r._mqtt.connect()
    return r, bus, c


class Device:
    """A slave's holding registers and coils; reply(unit, pdu): its RTU frame."""

    def __init__(self, regs=None, coils=None):
        self.regs, self.coils = dict(regs or {}), dict(coils or {})

    def reply(self, unit, pdu):
        a, n = int.from_bytes(pdu[1:3], "big"), int.from_bytes(pdu[3:5], "big")
        if pdu[0] in (3, 4):
            body = bytes([pdu[0], 2 * n]) + b"".join(
                self.regs.get(a + i, 0).to_bytes(2, "big") for i in range(n))
        elif pdu[0] == 1:
            body = bytes([1, 1, int(self.coils.get(a, False))])
        elif pdu[0] == 5:
            self.coils[a] = n == 0xFF00
            body = pdu
        elif pdu[0] == 6:
            self.regs[a] = n
            body = pdu
        else:
            body = pdu[:5]
        return modbus.rtu_wrap(unit, body)

    def __call__(self, unit, pdu):
        return [(0.0, self.reply(unit, pdu))]


async def until(cond, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            return False
        await asyncio.sleep(0.005)
    return True
