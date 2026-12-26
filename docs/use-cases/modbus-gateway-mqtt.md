---
title: "Modbus RTU to TCP gateway with MQTT"
description: "Turn a Modbus RTU serial line into a Modbus/TCP gateway for several masters with ser2netweb, and publish polled registers to MQTT or as a Sparkplug B edge node."
---

**🌐 [Türkçe](../tr/use-cases/modbus-gateway-mqtt.md) · [English](modbus-gateway-mqtt.md)**

# Modbus RTU↔TCP gateway with MQTT

Goal: Modbus/TCP masters reach the RTU slaves of one serial line through ser2netweb, and the
same gateway polls chosen registers and publishes them to an MQTT broker.

## Prerequisites

- ser2netweb installed on the computer with the RS-485 / RS-232 adapter of the RTU line,
  its web UI open (see [Share a USB serial device](share-serial-port.md), steps 1–2).
- The line's serial settings (for example 19200 baud, even parity) and the slaves' unit
  addresses and registers.
- For MQTT: a broker (host, port, user name and password, TLS where possible). MQTT needs
  the `paho-mqtt` package, which the standalone executables (and so the Linux packages) and
  the Docker image bundle; pip / pipx: the `mqtt` extra.
- Raspberry Pi 3/4: the mini UART has no parity, so Modbus RTU 8E1 needs the PL011
  ([Raspberry Pi](../LINUX-SERIAL.md#raspberry-pi)).

## Steps

1. **Add the gateway:** **Add mapping**, **Serial ↔ Network**, the serial port and the
   line's parameters, network mode `server`, protocol **`modbus`**, a TCP port. Modbus/TCP's
   usual port 502 is below 1024: on Linux it needs the `CAP_NET_BIND_SERVICE` capability
   ([Ports below 1024](../user-guide/service.md#ports-below-1024)), or use a port such as `1502`.
2. **Data handling:** the **Response timeout** (1 s by default, 0.01–60 s; it starts once the
   request has gone out on the line). Optional **Unit map**: `255=1, 0=1` sends a master's
   requests for unit 255 and unit 0 to RTU unit 1. With several slaves or masters on the
   line, see also [Gateway settings](../MODBUS-MQTT.md#gateway-settings): a pause for a slave
   that is switched off, requests that go first, masters that speak RTU over TCP, and answers
   from memory for masters that read the same registers.
3. **Masters** (**Clients and access**): **Allowed client IPs**; **Max connections**
   (1 by default: set it to the number of masters, a further one is disconnected at once);
   **Read-only** answers every request that is not a read with exception `0x01`, without
   putting it on the bus.
4. **Poll points** (edge mode, **Modbus register polling → MQTT**): the points JSON of the
   form, or **Edit the points as fields**. For example:
   ```json
   [
     {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32", "word_order": "CDAB"},
     {"name": "setpoint",    "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
      "writable": true, "min": 5, "max": 80}
   ]
   ```
   `address` is 0-based as on the wire (register 40001 is `"fn": 3, "address": 0`).
5. **MQTT publishing:** the broker, TLS and credentials, a **Base topic** (say
   `plant/line3`), the QoS, the **Value format** (`text` or `json`) and optionally **Publish
   each unit's state**. For Sparkplug B instead, **Payload format** *Sparkplug B (edge node)*
   with a **Sparkplug group ID** (default `ser2net`) and **Sparkplug edge node ID**.
6. **Create and save as default.** Then, in the edit form of the running gateway, **Read
   these points now** reads the points as typed, without saving or publishing them.

The same gateway in one REST API call (`$TOKEN`: a REST API token):

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://ser2netweb.example.com:8080/api/v1/mappings -d '{
  "name": "line-3-plc",
  "serial": {"port": "/dev/ttyUSB0", "baudrate": 19200, "parity": "E"},
  "network": {"mode": "server", "protocol": "modbus", "bind_ip": "0.0.0.0", "port": 1502,
              "max_connections": 4},
  "options": {"modbus_response_timeout_s": 0.5, "modbus_unit_map": {"255": 1}},
  "mqtt": {"enabled": true, "host": "broker.example.com", "port": 8883, "tls": true,
           "username": "line3", "password": "change-me", "base_topic": "plant/line3",
           "qos": 1, "value_format": "json", "unit_status": true},
  "modbus_poll": {"interval_s": 5, "points": [
    {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32"},
    {"name": "setpoint", "unit": 1, "fn": 3, "address": 10, "dtype": "int16",
     "scale": 0.1, "writable": true, "min": 5, "max": 80}]}
}'
```

## Check that it works

- A master reads through the gateway's port. A slave that doesn't answer within the
  response timeout gives exception `0x0B` (gateway timeout); while the serial port is gone,
  masters get `0x0A` at once.
- Which slave gives trouble: the **Modbus** tab of the row's **History**
  ([Statistics per unit](../MODBUS-MQTT.md#statistics-per-unit)).
- On the broker: `<topic>/status` reads `online`, `<topic>/<point>` carries each value at
  every poll, `<topic>/unit<N>/status` each unit's `online` / `offline`. Sparkplug B: an
  NBIRTH, a DBIRTH per unit, then DDATA.
- A write: publish a value to `<topic>/setpoint/set`; the answer comes on
  `<topic>/setpoint/set/result` (`ok` or `error: …`).
- No broker connection shows on the dashboard as **⚠ MQTT: no connection to …** with the
  reason; `GET /api/v1/status` gives each point's last value and why its last read failed.

## Limits

- One broker per mapping and no store and forward: nothing is kept while the broker (or the
  Sparkplug primary host) is away, and a command published meanwhile is not delivered later.
- Plain values are published at every poll, changed or not; only Sparkplug B reports by
  exception.
- `min`, `max`, `allowed` and `pulse_ms` limit MQTT writes only, not Modbus/TCP masters.
  Strings and register bits are read-only; a write goes to one point, never to a range.
- Who may write is up to the broker: let only trusted clients publish to `<topic>/+/set` and
  the node's NCMD / DCMD topics, and use TLS and a user name.
- A safe value is written only while ser2netweb runs: for outputs that must go safe when
  the gateway itself is gone, use a heartbeat register and the PLC's own watchdog.
- No retries are added: a unit that stops answering is polled with one point per cycle.
  Masters' requests for it still hold the line for the response timeout each, unless you set
  a [pause for units that don't answer](../MODBUS-MQTT.md#units-that-dont-answer).

## Reference

- [The points in Home Assistant](home-assistant.md)
- [Modbus and MQTT](../user-guide/modbus-mqtt.md) · [MQTT, Modbus, Sparkplug B](../MODBUS-MQTT.md)
  ([Modbus points](../MODBUS-MQTT.md#modbus-points), [Writes](../MODBUS-MQTT.md#writes),
  [Sparkplug B](../MODBUS-MQTT.md#sparkplug-b), [Limits](../MODBUS-MQTT.md#limits))
- [REST API](../user-guide/rest-api.md) · [Security](../user-guide/security.md) ·
  [Run as a service](../user-guide/service.md#ports-below-1024)
