---
title: "Use cases: complete set-ups step by step"
description: "Step-by-step ser2netweb set-ups: share a USB serial device, RFC 2217, a Modbus gateway with MQTT, Home Assistant, consoles, lab boards with AI, CAN."
---

**🌐 [Türkçe](../tr/use-cases/index.md) · [English](index.md)**

# Use cases

Complete set-ups, each from the prerequisites to a check that it works, with its limits and
links into the [guide](../user-guide/index.md).

- [Share a USB serial device over the network](share-serial-port.md): a device on a
  USB-serial adapter of a Windows or Linux computer becomes a TCP port for other computers.
- [RFC 2217 server for virtual COM ports](rfc2217-virtual-com.md): a remote program opens a
  local COM port or tty, and its baud rate, parity, RTS and DTR reach the device.
- [Modbus RTU↔TCP gateway with MQTT](modbus-gateway-mqtt.md): several masters on one RTU
  line, and polled registers published to MQTT or as a Sparkplug B edge node.
- [Modbus devices and serial lines in Home Assistant](home-assistant.md): points, units and
  lines announced by MQTT discovery, as sensors, switches and numbers.
- [Console server for network gear and boards](console-server.md): serial consoles of
  switches, routers and boards over telnet and in the browser, with the last output, a
  board's reset, BREAK and a history.
- [Lab boards for people, AI assistants and test rigs](lab-boards-ai.md): an assistant works on the
  boards you choose for it, a rig repeats a saved test, and a person can take over at any time.
- [CAN bus over Ethernet](can-over-ethernet.md): a USB-CAN adapter shared with developers'
  PCs through the browser, a client, python-can or socketcand.
