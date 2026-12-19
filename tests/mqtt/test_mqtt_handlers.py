"""MQTT publisher (ser2netweb/engine/mqtt_pub.py): the code it calls that fails, and what
arrives after it was closed. An injected client stands in for paho's (no broker).

  * an on_link / on_connect handler or a subscription's handler that raises is logged and
    nothing else breaks (the next message is handled, the link stays up);
  * a command on a wildcard subscription (# and +) reaches its handler;
  * after close(): a late disconnect or a failed attempt changes nothing; a disconnect
    that is the refusal already reported is not a second loss;
  * paho 1.x codes (numbers) read through paho's own texts, its unknown numbers as
    "code N";
  * MQTT 5 retained data without paho's property classes: published without the expiry;
  * PollSelect refuses a negative timeout as select() does.

Run: python3 tests/mqtt/test_mqtt_handlers.py
"""
from __future__ import annotations

import asyncio
import os
import socket
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb.config import MqttSettings
from ser2netweb.engine.mqtt_pub import MqttPublisher, PollSelect


class Info:
    def __init__(self, rc=0):
        self.rc = rc


class FakeClient:
    def __init__(self):
        self.published = []
        self.mids = 0

    def will_set(self, *a, **k):
        pass

    def subscribe(self, topic, qos=0):
        self.mids += 1
        return (0, self.mids)

    def publish(self, topic, payload, qos=0, retain=False, **options):
        self.published.append((topic, payload, qos, retain, options))
        return Info()


class Code:
    """paho 2's ReasonCode, as far as the publisher reads it."""

    def __init__(self, text, failure=True, value=None):
        self.text, self.is_failure, self.value = text, failure, value

    def __str__(self):
        return self.text


async def flush():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_handlers_that_raise():
    logs: list[str] = []
    fake = FakeClient()
    got: list[tuple] = []

    def on_link(up):
        raise RuntimeError(f"status page gone ({up})")

    def on_connect():
        raise ValueError("birth table locked")

    def bad_handler(topic, payload):
        raise KeyError(payload.decode())

    def wildcard(topic, payload):
        got.append((topic, payload))

    pub = MqttPublisher(MqttSettings(enabled=True, host="broker", base_topic="plant/a"),
                        logger=logs.append, client=fake, on_link=on_link, on_connect=on_connect,
                        subscriptions={"plant/a/x/set": bad_handler,
                                       "plant/+/cmd/#": wildcard})
    assert pub.connect()
    logs.clear()
    pub._paho_on_connect(fake, None, {}, Code("Success", failure=False))
    await flush()
    assert pub.state["state"] == "connected", pub.state
    assert "MQTT link handler failed: status page gone (True)" in logs, logs
    assert "MQTT on-connect handler failed: birth table locked" in logs, logs
    assert ("plant/a/status", b"online", 0, True, {}) in fake.published

    logs.clear()
    pub.handle_message("plant/a/x/set", b"7")
    assert logs == ["MQTT message on plant/a/x/set: '7'"], logs
    pub.handle_message("plant/b/cmd/reset/now", b"1")
    pub.handle_message("plant/b/cmd", b"2")           # '#' takes the level itself too
    pub.handle_message("plant/b/other/reset", b"3")   # no match: dropped
    pub.handle_message("plant/b/cmd/x", b"")          # an empty payload is never a command
    assert got == [("plant/b/cmd/reset/now", b"1"), ("plant/b/cmd", b"2")], got
    assert pub.state["state"] == "connected"

    # the link goes down: the handler is told (and fails again: logged)
    pub.handle_disconnect("connection reset", failed=True)
    assert pub.state["state"] == "down"
    assert logs[-2:] == ["MQTT link handler failed: status page gone (False)",
                         "MQTT: lost the connection to broker:1883: connection reset; trying "
                         "again"], logs[-2:]
    print("handlers that raise: logged, the link and the next messages unaffected; "
          "wildcard subscriptions  OK")


async def test_late_callbacks_after_close():
    logs: list[str] = []
    fake = FakeClient()
    pub = MqttPublisher(MqttSettings(enabled=True, host="broker", base_topic="plant/a"),
                        logger=logs.append, client=fake)
    assert pub.connect()
    pub._paho_on_connect(fake, None, {}, Code("Success", failure=False))
    await flush()
    assert pub.state["state"] == "connected"
    # a disconnect that is the refusal already reported: not a second loss
    pub.handle_disconnect("Not authorized", failed=True, refused=True)
    assert pub.state["state"] == "connected"
    pub.close()
    assert ("plant/a/status", b"offline", 0, True) == fake.published[-1][:4]
    state, n = dict(pub.state), len(logs)
    pub.handle_disconnect("connection reset", failed=True)
    pub._down("can't connect to broker:1883: timed out")
    pub.publish_raw("spBv1.0/g/NDATA/n", b"x")
    pub.publish_value("temp", b"21.5")
    pub._publish("plant/a/late", b"x")  # (the client was handed over: nothing to send with)
    pub._publish_rejected("Quota exceeded")
    await asyncio.wait_for(pub.restart(final=("plant/a/status", b"bye", 0, True)), 1)
    assert pub.state == state and len(logs) == n, (pub.state, logs[n:])
    assert fake.published[-1][0] == "plant/a/status", fake.published[-1]
    print("after close(): late disconnects, failures, refusals, publishes and a restart "
          "change nothing  OK")


async def test_paho1_codes():
    logs: list[str] = []
    fake = FakeClient()
    pub = MqttPublisher(MqttSettings(enabled=True, host="broker", base_topic="p"),
                        logger=logs.append, client=fake)
    assert pub.connect()
    texts = {5: "Connection Refused: not authorised."}
    pub._paho = types.SimpleNamespace(
        connack_string=lambda rc: texts[rc],
        error_string=lambda rc: {7: "The connection was lost."}[rc])
    pub._paho_on_connect(fake, None, {}, 5)
    await flush()
    assert logs[-1] == ("MQTT: broker:1883 refused the connection: Connection Refused: not "
                        "authorised.; trying again"), logs
    assert pub._text(7) == "The connection was lost."
    assert pub._text(99, connack=True) == "code 99", "a number paho has no text for"
    pub._paho = None
    assert pub._text(3) == "code 3"
    print("paho 1.x numbers: paho's texts, else 'code N'  OK")


async def test_v5_expiry_without_property_classes():
    fake = FakeClient()
    pub = MqttPublisher(MqttSettings(enabled=True, host="broker", base_topic="p", retain=True,
                                     protocol="5", message_expiry_s=60),
                        client=fake)
    assert pub.connect()
    pub._paho_on_connect(fake, None, {}, Code("Success", failure=False))
    await flush()
    names = ("paho.mqtt.packettypes", "paho.mqtt.properties")
    saved = {n: sys.modules.get(n) for n in names}
    try:
        for n in names:
            sys.modules[n] = None  # (an import of it fails: no paho beside the client)
        pub.publish_value("temp", b"21.5")
    finally:
        for n, mod in saved.items():
            if mod is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = mod
    assert fake.published[-1] == ("p/temp", b"21.5", 0, True, {}), fake.published[-1]
    try:
        import paho.mqtt.properties  # noqa: F401
    except ImportError:
        print("SKIP: retained data with the expiry property (no paho-mqtt here)")
    else:
        pub.publish_value("temp", b"21.6")
        options = fake.published[-1][4]
        assert options["properties"].MessageExpiryInterval == 60, options
    print("MQTT 5 retained data: the expiry when paho can make it, else without  OK")


def test_poll_select_timeout():
    try:
        PollSelect.select([], [], [], -0.5)
        raise AssertionError("a negative timeout was taken")
    except ValueError as e:
        assert str(e) == "timeout must be non-negative" or sys.platform == "win32", e
    # a socket pair (empty lists are refused by Windows' select): writable at once,
    # readable once the other end sent something
    a, b = socket.socketpair()
    try:
        assert PollSelect.select([a], [a], [], 0) == ([], [a], [])
        b.sendall(b"x")
        r, w, x = PollSelect.select([a], [], [], 5)
        assert (r, w, x) == ([a], [], []), (r, w, x)
    finally:
        a.close()
        b.close()
    print("PollSelect: a negative timeout refused as select() does; readable / writable  OK")


def main():
    asyncio.run(test_handlers_that_raise())
    asyncio.run(test_late_callbacks_after_close())
    asyncio.run(test_paho1_codes())
    asyncio.run(test_v5_expiry_without_property_classes())
    test_poll_select_timeout()
    print("\nPASS: MQTT publisher handlers and late callbacks")


if __name__ == "__main__":
    main()
