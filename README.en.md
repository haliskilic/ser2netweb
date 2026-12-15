<!-- ser2netweb — README (English). Türkçe (default): README.md -->

**🌐 [Türkçe](README.md) · [English](README.en.md) · [Website & Docs](https://haliskilic.github.io/ser2netweb/)**

# ser2netweb

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE) [![Commercial license](https://img.shields.io/badge/Commercial-license%20available-green.svg)](COMMERCIAL_LICENSE.md) [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/haliskilic)

**Serial ports and CAN buses on the network, managed from a web page.** Cross-platform (Linux
and Windows), pure Python, with a web UI, REST API, LAN cluster, and traffic history.

![Dashboard: mappings, live status, search and bulk actions, LAN cluster panel](docs/screenshots/02-dashboard.png)

## What it is

Industrial equipment, PLCs, lab instruments, modems, and console ports speak serial
(RS-232/485, USB-serial) or CAN. **ser2netweb** exposes local serial ports over TCP or UDP
(raw, telnet, RFC 2217, or Modbus RTU↔TCP) and shares USB-CAN / SocketCAN adapters over the
network — all configured from a password-protected web UI or REST API, with automatic recovery
and optional multi-node management.

Typical uses: sharing USB-serial devices on a Linux or Windows server, bridging SCADA /
Modbus-RTU buses to remote masters or MQTT, accessing switch/router/board consoles over the
network, and sharing lab CAN buses with workstations.

> **ser2netweb** (named `ser2net` up to 2.9.x) is an independent Python project. It is not
> affiliated with or derived from Corey Minyard's GPL-2.0
> [ser2net](https://github.com/cminyard/ser2net), whose configuration files it can import, and
> its commercial license covers only this project.

## Features at a glance

- **Serial ↔ network:** TCP server & connect-out client (with failover), UDP, serial↔serial,
  optional per-mapping TLS, raw / telnet / RFC 2217, RS-485 auto-RTS, port pools, single-writer
  sharing, virtual COM clients ([VIRTUAL-COM](docs/VIRTUAL-COM.md)), and `ser2net` config import
  ([MIGRATING-FROM-SER2NET](docs/MIGRATING-FROM-SER2NET.md)).
- **Modbus & MQTT:** multi-master Modbus RTU↔TCP gateway, edge polling to MQTT and Sparkplug B
  with safe writes, and serial-line MQTT publishing ([MODBUS-MQTT](docs/MODBUS-MQTT.md)).
- **CAN buses:** SocketCAN (Linux) and Kvaser CANlib (Windows) shared over the network, live
  trace, DBC/ARXML/KCD/SYM decoding, rest-bus simulation, recordings/replay, USB/IP lending,
  and the MIT-licensed `ser2netweb-can` client ([CAN guide](docs/CAN.md)).
- **Traffic history & web console:** circular, hash-chained history per line with search,
  Modbus decoding, export (text, CSV, pcapng, candump, BLF), virtual replay, and archiving to
  folder, SFTP, FTPS, SMB, WebDAV, or S3; in-browser xterm.js console, sequences,
  XMODEM/YMODEM, content alerts, and U-Boot environment management.
- **Operations & security:** English/Turkish web UI, live vs. default settings, change history,
  REST API (OpenAPI 3.0 + scoped tokens), LAN cluster & fleet updates, Prometheus `/metrics`,
  webhook/e-mail notifications, RBAC, TOTP 2FA, LDAP/AD & OIDC SSO ([SSO](docs/SSO.md)), and
  reverse-proxy support ([REVERSE-PROXY](docs/REVERSE-PROXY.md)).

Full details: [docs/GUIDE.md](docs/GUIDE.md).

## Screenshots

| Dashboard | Web console |
|---|---|
| ![Dashboard](docs/screenshots/02-dashboard.png) | ![Web console](docs/screenshots/05-console.png) |

| CAN live trace | Traffic history |
|---|---|
| ![CAN live trace](docs/screenshots/can-02-trace.png) | ![Traffic history](docs/screenshots/08-history.png) |

## Install

Four most common ways below — Homebrew, AUR, Snap, standalone Linux binary, pipx/pip, and
offline source install are in [Install & run](docs/GUIDE.md#install--run) (and on the
[project website](https://haliskilic.github.io/ser2netweb/)).

**Windows** (10/11, Server 2016+):
```powershell
winget install haliskilic.ser2netweb
ser2netweb                                  # first run asks for the web UI address
```
Or download `ser2netweb-windows-x64.exe` from
[GitHub Releases](https://github.com/haliskilic/ser2netweb/releases) (`--install-service` sets
up the Windows service; Scoop, Chocolatey, firewall: [docs/WINDOWS.md](docs/WINDOWS.md)).

**Debian, Ubuntu, Raspberry Pi OS (APT):**
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update && sudo apt install ser2netweb
sudo systemctl enable --now ser2netweb
```

**Fedora, RHEL, AlmaLinux, Rocky 8+, openSUSE (DNF / zypper):**
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb                 # openSUSE: see docs/PACKAGES.md
sudo systemctl enable --now ser2netweb
```
Repository signing key fingerprint: `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`
([docs/PACKAGES.md](docs/PACKAGES.md)).

**Docker** (amd64, arm64, arm/v7):
```bash
docker compose up -d                        # edit devices: and ports: in docker-compose.yml first
```
Image: `ghcr.io/haliskilic/ser2netweb:latest` (also `haliskilic/ser2netweb` on Docker Hub;
details: [docs/DOCKER.md](docs/DOCKER.md)).

## Quick start

1. **Start ser2netweb.** Interactive first run asks for the bind address and port (default
   `8080`); services listen on `127.0.0.1:8080`.
2. **Set the admin password** on the first web screen (or headless:
   `ser2netweb --set-password admin`).
3. **Add a mapping:** pick a serial port (`COM3`, `/dev/ttyUSB0`, …), baud rate, and TCP port
   (e.g. `4001`), then save.

On Linux, non-service users need serial group access (`dialout` / `uucp`):
[docs/LINUX-SERIAL.md](docs/LINUX-SERIAL.md). Enable TLS when binding a network interface:
[Security](docs/GUIDE.md#security). Run `ser2netweb --help` for all CLI flags
([reference](docs/GUIDE.md#command-line-options)).

## Documentation

- **[Documentation index](docs/README.md)** — all topic guides (CAN, Docker, Windows, APT/DNF
  repos, Linux serial, virtual COM, Modbus/MQTT, SSO, reverse proxy, privacy, packaging,
  signing).
- **[Full User Guide](docs/GUIDE.md)** ([Türkçe Rehber](docs/tr/REHBER.md)) ·
  **[Online docs](https://haliskilic.github.io/ser2netweb/docs/)**
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md) ·
  [SECURITY.md](SECURITY.md) · [ROADMAP.md](ROADMAP.md)

## License & Support

ser2netweb is **dual-licensed**: [GNU AGPL-3.0](LICENSE), or a **commercial license** for
closed-source products, devices, or SaaS without AGPL-3.0 obligations
([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md), **mail@haliskilic.com.tr**). The
`ser2netweb-can` client is MIT. Third-party notices:
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md). Contributions use a one-time
[Contributor License Agreement](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823).

Copyright © 2026 Halis KILIÇ.

If ser2netweb helps your work, consider **[sponsoring on GitHub Sponsors](https://github.com/sponsors/haliskilic)**
or **[buying me a coffee](https://buymeacoffee.com/haliskilic)**.
