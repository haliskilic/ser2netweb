---
title: "User guide: install, use and run it"
description: "The ser2netweb guide, one topic per page: installing it, sharing serial ports and CAN buses on the network, the web UI, REST API, security and updates."
---

**🌐 [Türkçe](../tr/kilavuz/index.md) · [English](index.md)**

# ser2netweb guide

Everything about ser2netweb, one topic per page: every feature in detail, every way to install and
run it, the web UI, the REST API, security, running it as a service and the files it keeps.
The [README](../../README.md) is the short introduction. The topic guides go deeper where these
pages link to them: [CAN buses](../CAN.md), [Docker](../DOCKER.md),
[Windows](../WINDOWS.md), [package repositories](../PACKAGES.md),
[Linux serial ports](../LINUX-SERIAL.md), [MQTT, Modbus and Sparkplug B](../MODBUS-MQTT.md),
[LDAP / AD and OIDC](../SSO.md), [reverse proxy](../REVERSE-PROXY.md),
[moving from the classic ser2net](../MIGRATING-FROM-SER2NET.md),
[virtual COM ports](../VIRTUAL-COM.md), [privacy](../PRIVACY.md), [code signing](../maintainers/SIGNING.md),
[packaging for a distribution](../maintainers/PACKAGING.md).

## Purpose

Industrial devices, PLCs, instruments, GPS/modems, microcontrollers and console ports
usually speak **serial** (RS-232/485/USB-serial). `ser2netweb` bridges each serial port to
a **TCP/UDP endpoint** so any computer on the network can reach it, and manages
everything from a **password-protected web UI** — no CLI or hand-edited config files.

**Typical use cases:**
- Expose 10+ USB-serial devices attached to one server to networked applications
- Reach SCADA / Modbus-RTU devices from remote clients (raw or RFC2217)
- Network access to device consoles (switches, routers, embedded boards)
- RFC2217 for devices that need remote baud/parity changes
- Bridge two serial ports together (serial↔serial)
- Share a lab's CAN bus (a USB-CAN adapter such as a Kvaser Leaf v3) with developers' PCs

**Guides** (in `docs/`): [Docker](../DOCKER.md) · [Windows](../WINDOWS.md) ·
[Linux package repositories](../PACKAGES.md) ·
[Linux serial ports](../LINUX-SERIAL.md) · [CAN buses](../CAN.md) ·
[reverse proxy](../REVERSE-PROXY.md) ·
[MQTT, Modbus points and Sparkplug B](../MODBUS-MQTT.md) ·
[LDAP / AD and OIDC sign-in](../SSO.md) ·
[moving from the classic ser2net](../MIGRATING-FROM-SER2NET.md) ·
[virtual COM ports on the client](../VIRTUAL-COM.md) · [privacy](../PRIVACY.md) ·
[code signing](../maintainers/SIGNING.md) ·
[packaging for a distribution](../maintainers/PACKAGING.md).

## Start here

New to ser2netweb? Read these in order:

1. [Install & run](install.md): pick the way that fits your system, install it and start it.
2. [Usage](usage.md): add a mapping, start it and watch it on the dashboard and in the console.
3. [Console commands and sequences](console.md): talk to a device from the browser and keep
   the commands you send to it.
4. [Live and default settings](live-settings.md): a change runs at once; *Save as default*
   keeps it after a restart.
5. [Security](security.md): before the web UI or a mapping is reachable from a network.
6. [Run as a service](service.md): start ser2netweb with the computer.
7. [Updates](updates.md): how a new release reaches you.

Then as you need them: [traffic history](traffic-history.md), [CAN buses](can.md),
the [REST API](rest-api.md), the [LAN cluster](cluster.md), the
[bootloader environment](bootloader.md), and complete set-ups step by step in the
[use cases](../use-cases/index.md).

## Contents

**Getting started**

- [Features](features.md): bridges, protocols, web UI, monitoring, notifications, accounts
- [Modbus and MQTT](modbus-mqtt.md): the gateway, Modbus points, MQTT, Sparkplug B
- [Install & run](install.md): every way to install, the requirements, Docker, moving from ser2net
- [Command-line options and environment variables](command-line.md): every option and environment variable
- [Usage](usage.md): mappings in the web UI, the console, Settings, /metrics

**Working with mappings and buses**

- [Live and default settings](live-settings.md): a change runs at once; Save as default keeps it
- [Traffic history of serial and network lines](line-history.md): what a mapping records, replay as a virtual device
- [Console commands and sequences](console.md): saved commands, sequences on many mappings, file sending
- [Change history](change-history.md): versions of the configuration, differences, restore
- [Content alerts](content-alerts.md): rules that report a text or bytes in the traffic
- [Bootloader environment](bootloader.md): a board's U-Boot environment over its serial console (Preview)
- [CAN buses](can.md): a USB-CAN adapter shared over the network
- [Traffic history](traffic-history.md): the History tab, downloads, sizes, other nodes
- [Archive destinations](archives.md): the history kept elsewhere: folder, SFTP, FTPS, SMB, WebDAV, S3

**Running it**

- [REST API](rest-api.md): JSON at /api/v1 with tokens, examples
- [Security](security.md): passwords, TLS, roles, before opening it to a network
- [LAN cluster](cluster.md): trust between nodes, upgrading a cluster
- [Run as a service](service.md): systemd, the Windows service, Docker, ports below 1024
- [Updates](updates.md): the release check, Install, the cluster, the Linux updater
- [Automatic and fleet updates](fleet-updates.md): automatic patch installs, update rings, many nodes
- [Configuration & state files](configuration.md): the data folder, config.json, backups, logs, secrets
- [License](license.md): AGPL-3.0 or commercial, the tests

**Use cases**

- [Share a USB serial device](../use-cases/share-serial-port.md)
- [RFC 2217 server for virtual COM ports](../use-cases/rfc2217-virtual-com.md)
- [Modbus RTU↔TCP gateway with MQTT](../use-cases/modbus-gateway-mqtt.md)
- [Console server](../use-cases/console-server.md)
- [CAN bus over Ethernet](../use-cases/can-over-ethernet.md)

## Screenshots

**Dashboard — the summary, mappings with live status, search and bulk actions, the LAN cluster panel:**

![Dashboard](../screenshots/02-dashboard.png)

**LAN cluster — every node's mappings in one table; per-node health + remote start/stop:**

![Cluster](../screenshots/06-cluster.png)

**CAN bus — live trace, error counters and bus load; identifiers, signals, diagnosis and bit timing in tabs grouped as Live, Record, Sending and Setup:**

![CAN bus](../screenshots/can-02-trace.png)

| Add mapping (the essentials first, the other settings in folded sections) | In-browser serial console, hex view |
|---|---|
| ![Mapping form](../screenshots/03-add-mapping.png) | ![Console](../screenshots/05-console.png) |

| Settings → Notifications | Login |
|---|---|
| ![Settings](../screenshots/04-settings.png) | ![Login](../screenshots/01-login.png) |
