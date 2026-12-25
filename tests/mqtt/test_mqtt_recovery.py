"""MQTT and Sparkplug B sessions that begin, break and end in unusual ways.

With paho-mqtt against the test broker (skipped without it), and without paho where a
stand-in will do. Checks:
  * a message whose topic is not valid UTF-8 is ignored (logged), and commands still arrive;
  * paho's network thread has ended: the publisher says so and connects again;
  * an unexpected error in one of paho's callbacks is logged (at most once a minute) and
    does not end the connection for good;
  * a broker host that is no host name keeps MQTT off, with the reason;
  * a broker that takes the client and drops it again and again: the first rounds are logged,
    then a line now and then; once a connection holds, that is logged;
  * bdSeq goes up by one per CONNECT across clean stops and starts; a connection that ends
    while the births go out does not count as born;
  * the bdSeq file: one that is in use for a moment is waited for, one that can't be read is
    not replaced, storing is tried again with the next session.

Run: python3 tests/mqtt/test_mqtt_recovery.py
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import ROOT  # noqa: F401  (sys.path setup)
from tests._modbus_edge import until
from tests._mqtt_broker import MqttBroker, _packet
from tests._optional import need
from tests.mqtt.test_mqtt_link import Code, FakeClient
from tests.mqtt.test_sparkplug_node import node_with, sent

from ser2netweb import config
from ser2netweb.config import MappingConfig, MqttSettings
from ser2netweb.engine import mqtt_pub, sparkplug, sparkplug_node
from ser2netweb.engine.mqtt_pub import MqttPublisher

DCMD = "spBv1.0/ser2net/DCMD/PLC/"


def plc(port):
    return MappingConfig.from_dict({
        "name": "PLC", "serial": {"port": "/dev/ttyS0"},
        "network": {"mode": "server", "protocol": "modbus", "port": 1502},
        "mqtt": {"enabled": True, "host": "127.0.0.1", "port": port, "base_topic": "t",
                 "payload_format": "sparkplug_b"},
        "modbus_poll": {"points": [{"name": "sp", "unit": 1, "fn": 3, "address": 0,
                                     "dtype": "uint16", "writable": True}]}})


async def test_unreadable_topic():
    logs, writes = [], []
    with MqttBroker() as broker:
        node = sparkplug_node.SparkplugNode(plc(broker.port), logs.append,
                                            lambda p, v, refused=None: writes.append(v))
        pub = node.publisher()
        pub.connect()
        try:
            assert await until(lambda: DCMD + "+" in broker.subscriptions), logs
            topic = DCMD.encode() + b"\xff\xfe"
            for c in list(broker._clients):
                for _ in range(3):
                    c.send(_packet(0x30, len(topic).to_bytes(2, "big") + topic + b"x"))
            broker.publish(DCMD + "unit1", sparkplug.encode_payload(sparkplug.Payload(
                1, [sparkplug.Metric("sp", sparkplug.DataType.UInt16, 7)], None)))
            assert await until(lambda: writes == [7]), (writes, logs)
            assert sum("topic is not valid UTF-8" in m for m in logs) == 1, logs
            assert len(broker.connects) == 1, "the connection was lost"
        finally:
            await node.aclose()
    print("a topic that is not UTF-8 is ignored; the next command is taken  OK")


async def test_ended_thread():
    logs = []
    with MqttBroker() as broker, mock.patch.object(mqtt_pub, "THREAD_CHECK_S", 0.1), \
            mock.patch.object(threading, "excepthook", lambda _a: None):
        pub = MqttPublisher(MqttSettings(enabled=True, host="127.0.0.1", port=broker.port,
                                         base_topic="t"), logger=logs.append)
        pub.connect()
        try:
            assert await until(lambda: pub.state["state"] == "connected"), logs
            real = pub._client._loop

            def broken(*a, **k):
                pub._client._loop = real
                raise RuntimeError("an error paho does not expect")
            pub._client._loop = broken
            assert await until(lambda: len(broker.connects) == 2), logs
            assert await until(lambda: pub.state["state"] == "connected"), pub.state
            assert sum("network thread had ended" in m for m in logs) == 1, logs
        finally:
            await pub.aclose()
    print("paho's network thread ended: said, and connected again  OK")


async def test_callback_error():
    logs, asked = [], []

    def will():
        asked.append(1)
        if len(asked) > 1:
            raise ValueError("no will today")
        return "t/will", b"x", 0, False
    with MqttBroker() as broker, \
            mock.patch.object(threading, "excepthook", lambda _a: None):
        pub = MqttPublisher(MqttSettings(enabled=True, host="127.0.0.1", port=broker.port,
                                         base_topic="t"), logger=logs.append, will=will)
        pub.connect()
        try:
            assert await until(lambda: pub.state["state"] == "connected"), logs
            broker.drop()
            assert await until(lambda: len(broker.connects) == 2), logs
            assert await until(lambda: any("no will today" in m for m in logs)), logs
            # (its CONNACK handled too: coming later, it would make up for the loss told next)
            assert await until(lambda: pub._sessions == 2), pub.state
            pub._paho_on_disconnect(pub._client, None, 0)
            await asyncio.sleep(0.05)
            said = [m for m in logs if "no will today" in m]
            assert len(said) == 1 and "unexpected error in on_disconnect" in said[0], logs
            # (the loss itself is told all the same)
            assert await until(lambda: pub.state["state"] != "connected"), pub.state
        finally:
            await pub.aclose()
    print("an error in a paho callback: logged once, and connected again  OK")


async def test_bad_host():
    for host in ("mqtt..example.com", ".broker.example.com", "a" * 64 + ".example.com"):
        logs = []
        pub = MqttPublisher(MqttSettings(enabled=True, host=host, base_topic="t"),
                            logger=logs.append, client=FakeClient())
        assert pub.connect() is False
        assert pub.state["state"] == "off" and "not a host name" in pub.state["error"], pub.state
        assert len(logs) == 1 and "MQTT publishing disabled" in logs[0], logs
        await pub.aclose()
    for host in ("::1", "10.0.0.1", "broker", "broker.example.com."):
        assert mqtt_pub._host_problem(host) == "", host
    print("a broker host that is no host name: MQTT off, with the reason  OK")


async def test_flapping_log():
    logs, fake = [], FakeClient()
    pub = MqttPublisher(MqttSettings(enabled=True, host="b", base_topic="t"),
                        logger=logs.append, client=fake)
    pub.connect()
    logs.clear()

    async def rounds(n):
        for _ in range(n):
            pub._paho_on_connect(fake, None, {}, Code("Success", failure=False))
            pub._paho_on_disconnect(fake, None, {}, Code("Unspecified error"), None)
            await asyncio.sleep(0)
            pub._down("can't connect to b:1883: refused")  # (it restarts)
            await asyncio.sleep(0)
        await asyncio.sleep(0.02)
    await rounds(200)
    assert 4 <= len(logs) <= 12, (len(logs), logs[:12])
    said = len(logs)
    pub._flap_line = 0.0  # (15 minutes later)
    await rounds(1)
    assert len(logs) == said + 1 and "still trying: 201 connections in a row" in logs[-1], logs
    with mock.patch.object(mqtt_pub, "STEADY_S", 0.05):
        pub._paho_on_connect(fake, None, {}, Code("Success", failure=False))
        assert await until(lambda: any("holds again after 201" in m for m in logs), 5), logs
        assert pub.state["state"] == "connected"
        await asyncio.sleep(0.06)
        pub._paho_on_disconnect(fake, None, {}, Code("Unspecified error"), None)
        await asyncio.sleep(0.02)
    assert "lost the connection" in logs[-1], logs[-2:]
    await pub.aclose()
    print("a broker that keeps dropping the client: a few lines, then one now and then  OK")


async def test_bdseq_per_connect():
    with MqttBroker() as broker, tempfile.TemporaryDirectory() as d:
        for run in range(3):
            node = sparkplug_node.SparkplugNode(plc(broker.port), lambda _m: None,
                                                lambda *a, **k: None, state_dir=d)
            pub = node.publisher()
            pub.connect()
            assert await until(lambda n=run, p=pub: len(broker.connects) == n + 1
                               and p.state["state"] == "connected")
            await node.aclose()
        wills = [sparkplug.decode_payload(c["will"][1]).metrics[0].value for c in broker.connects]
        assert wills == [0, 1, 2], wills
    print("bdSeq goes up by one per CONNECT across clean stops  OK")


def test_cut_during_births():
    node, pub, client = node_with()
    publish = client.publish

    def cut(topic, *a, **k):  # (paho's thread, while the event loop sends the births)
        publish(topic, *a, **k)
        if "/NBIRTH/" in topic:
            client.publish = publish
            pub._paho_on_disconnect(client, None)
    client.publish = cut
    pub.handle_connect()
    assert node._born is False, "born in a session that is gone"
    node.update({"temp": 1.0})
    assert not sent(client, "DDATA", "unit1")
    pub.handle_connect()
    assert node._born and len(sent(client, "NBIRTH")) == 2
    print("a connection that ends during the births: the next session is not born yet  OK")


def test_bdseq_file():
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, sparkplug_node.BDSEQ_FILE)
        for key in ("g/a", "g/b", "ser2net/Line_3_PLC"):
            sparkplug_node.save_bdseq(path, key, 5)
        real_replace, real_open, held = os.replace, open, [0]

        def in_use(*a, **k):
            if held[0]:
                held[0] -= 1
                raise PermissionError(13, "in use")
            return real_replace(*a, **k)

        def unreadable(name, mode="r", *a, **k):
            if name == path and held[0]:
                held[0] -= 1
                raise PermissionError(13, "in use")
            return real_open(name, mode, *a, **k)

        def stored():
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        # (Windows' wait, on every platform)
        with mock.patch.object(config, "REPLACE_WAIT_S", 5.0), \
                mock.patch.object(sparkplug_node, "REPLACE_WAIT_S", 5.0):
            with mock.patch.object(os, "replace", in_use):
                held[0] = 2
                sparkplug_node.save_bdseq(path, "g/a", 6)
            with mock.patch.object(sparkplug_node, "open", unreadable, create=True):
                held[0] = 2
                sparkplug_node.save_bdseq(path, "g/a", 7)
        assert stored() == {"g/a": 7, "g/b": 5, "ser2net/Line_3_PLC": 5}, stored()
        with mock.patch.object(sparkplug_node, "open", unreadable, create=True):
            held[0] = 1
            try:
                sparkplug_node.save_bdseq(path, "g/a", 8, wait=False)
                raise AssertionError("a file that can't be read was replaced")
            except PermissionError:
                pass
        assert len(stored()) == 3, stored()

        logs = []
        node, pub, client = node_with(state_dir=d, logs=logs)
        save = sparkplug_node.save_bdseq
        with mock.patch.object(sparkplug_node, "save_bdseq", side_effect=OSError("in use")):
            pub._paho_on_disconnect(client, None)
        with mock.patch.object(sparkplug_node, "save_bdseq", save):
            pub._paho_on_disconnect(client, None)
        assert stored()["ser2net/Line_3_PLC"] == node.bdseq == 8, (stored(), node.bdseq)
        assert [("can't be stored" in m, "stored in" in m and "again" in m)
                for m in logs if "bdSeq" in m] == [(True, True), (False, True)] or \
            len([m for m in logs if "bdSeq" in m]) == 2, logs
    print("the bdSeq file: waited for, never replaced unread, tried again  OK")


async def main():
    test_cut_during_births()
    test_bdseq_file()
    await test_bad_host()
    await test_flapping_log()
    if need("paho.mqtt", what="the MQTT client against a test broker"):
        await test_unreadable_topic()
        await test_ended_thread()
        await test_callback_error()
        await test_bdseq_per_connect()
    print("\nPASS: MQTT recovery")


if __name__ == "__main__":
    asyncio.run(main())
