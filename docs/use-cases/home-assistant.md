---
title: "Modbus devices and serial lines in Home Assistant"
description: "Let ser2netweb announce a Modbus gateway's points, its units and serial lines to Home Assistant by MQTT discovery: set-up, units and classes, removal, limits."
---

**🌐 [Türkçe](../tr/use-cases/home-assistant.md) · [English](home-assistant.md)**

# Modbus devices and serial lines in Home Assistant

Goal: the points of a Modbus gateway (or the lines of a serial device) appear in Home
Assistant by themselves, as sensors, switches and numbers with the right limits, and turn
*unavailable* when the device or ser2netweb is gone. No YAML in Home Assistant.

## Prerequisites

- ser2netweb 3.13.0 or later with a mapping that publishes to an MQTT broker in the **plain**
  format: a [Modbus gateway with poll points](modbus-gateway-mqtt.md) or a serial line.
- Home Assistant with its [MQTT integration](https://www.home-assistant.io/integrations/mqtt/)
  connected to the same broker and discovery on (its default), in a version that knows device
  discovery messages (`homeassistant/device/…`).
- Broker access rules, if there are any: the mapping's user must be allowed to publish to
  `homeassistant/device/#` and to read `homeassistant/status`; Home Assistant's to read
  `<topic>/#` and to publish to `<topic>/+/set`.

## Steps

1. In the mapping form, **MQTT publishing**, tick **Announce to Home Assistant**. Leave the
   **Discovery prefix** at `homeassistant` unless it was changed there.
2. For each Modbus point, add what Home Assistant can't know: with **Edit the points as
   fields**, or in the points JSON:
   ```json
   [
     {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32",
      "unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"},
     {"name": "energy", "unit": 1, "fn": 3, "address": 100, "dtype": "uint32", "scale": 0.01,
      "unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"},
     {"name": "setpoint", "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
      "writable": true, "min": 5, "max": 80, "unit_of_measurement": "°C"},
     {"name": "pump", "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": true}
   ]
   ```
   The keys are optional. A sensor with a unit or a state class gets a graph, one with a state
   class long-term statistics; the values are Home Assistant's
   [device classes](https://www.home-assistant.io/integrations/sensor/#device-class) and state
   classes.
3. **Apply** the mapping. In Home Assistant, *Settings → Devices & services → MQTT* lists a
   device for the mapping and one for each Modbus unit.

## What appears

| In ser2netweb | In Home Assistant |
|---|---|
| the mapping | a device with a *Connectivity* sensor: the mapping runs and is connected to the broker |
| a serial line (not Modbus) | a sensor *Last line*, cut to 255 characters |
| a Modbus unit with points | a device with a *Connectivity* sensor: the unit answers its polls |
| a register | a sensor |
| a coil, a discrete input, a register's `bit` | a binary sensor |
| a writable coil | a switch |
| a writable register | a number between its `min` and `max` (else its type's range); with `allowed` (up to 50 values) a list to choose from |

On a **Read-only** mapping writable points are sensors. A write-only point (`"poll": false`)
has a switch or number without a known state. The points' limits, retained values
and QoS work as before.

## Check that it works

- The mapping's log says `Home Assistant discovery: 3 device(s) with 7 entities published
  under homeassistant/`.
- Unplug a unit: after 3 polls without an answer its *Connectivity* says *Disconnected* and
  its points are unavailable. Stop the mapping: all of them are.
- Flip a switch in Home Assistant: `<topic>/<point>/set/result` on the broker says `ok`, or
  why the write was refused.

## Take it away again

Untick **Announce to Home Assistant** (or delete the mapping, switch its MQTT off, move it to
another broker): the devices leave Home Assistant. A point or unit you remove goes alone; a
**renamed** point is a new entity, a renamed mapping only gets its new name.

The broker must be connected at that moment. If it isn't, the devices are taken back when a
mapping of this ser2netweb connects to that broker again. With none left, or for a mapping that
moved to another broker while the old one was away, delete the retained
messages under `homeassistant/device/` yourself (publish an empty retained message to each).
Before you go back to ser2netweb 3.12 or earlier, untick the box: those versions don't clean
up.

## Limits

- Whoever may use Home Assistant may press its switches: a writable point there is a writable
  point on the bus. Leave `writable` out, or use **Read-only**, for what must not be written.
- Not with Sparkplug B, and not for CAN buses.
- A point whose name has a line break or another control character is left out (the log names
  it): Home Assistant takes none in a topic.
- The units' states on `<topic>/unit<N>/status` are retained. Those published only for Home
  Assistant are cleared with the devices, if the broker is connected then; with **Publish each
  unit's state** they stay, as before.
- The discovery messages are retained; they are sent after each connect to the broker and
  again, after 1 to 5 seconds, when `homeassistant/status` says `online`. If Home Assistant's
  birth message was moved to another topic, only the first applies.
- Values that aren't retained show as *unknown* after a restart of Home Assistant until the
  next poll; **Retain the data** avoids that.
- A `device_class` that Home Assistant doesn't know, or one that doesn't go with the unit of
  measurement, makes it leave the entity out or warn: see its log.

## Reference

- [MQTT, Modbus, Sparkplug B](../MODBUS-MQTT.md#home-assistant) · [Modbus gateway with MQTT](modbus-gateway-mqtt.md) ·
  [Configuration & state files](../user-guide/configuration.md)
