**English** · [Türkçe](README.tr.md) · [Website](https://haliskilic.github.io/ser2netweb/) · [Documentation](https://haliskilic.github.io/ser2netweb/docs/)

# ser2netweb

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE) [![Commercial license](https://img.shields.io/badge/Commercial-license%20available-green.svg)](COMMERCIAL_LICENSE.md) [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/haliskilic)

**ser2netweb puts serial ports and CAN buses on the network, managed from a web page:** a free,
open-source bridge for Windows, Linux and macOS, for anyone who needs an RS-232 / RS-485 or
USB-serial device (PLC, meter, instrument, modem, console port) or a USB-CAN adapter from another computer.
Not the classic ser2net: an independent project, unrelated to Corey Minyard's [ser2net](https://github.com/cminyard/ser2net) ([more](#license)).

Why: a serial device talks to one cable and one PC. ser2netweb gives each port a network address (raw
TCP, telnet, RFC 2217, UDP or a Modbus RTU↔TCP gateway) that any program on the network can open,
reopens the port after an unplug, and runs as a service you set up in a browser, not a config file.

- **Serial ↔ network:** TCP server or client, UDP, serial↔serial; raw, telnet, RFC 2217; TLS; RS-485.
- **Modbus and MQTT:** several masters on one RTU bus (Modbus/TCP, RTU over TCP); points and lines to
  MQTT and [Home Assistant](docs/use-cases/home-assistant.md), points to Sparkplug B too.
- **CAN buses:** SocketCAN and Kvaser adapters shared over the network, with trace, DBC signals and replay.
- **In the browser:** live state of every mapping; a serial console that opens with the device's last
  output, with a hex view, saved commands, DTR / RTS (a board's reset) and BREAK.
- **Traffic history:** each line's sessions and bytes, searchable, exported (pcapng, CSV), replayable.
- **AI assistants (MCP):** [Claude Code, Cursor or VS Code](docs/user-guide/ai-assistants.md) can read device
  output and, with a token for chosen lines and actions, [work on lab boards](docs/user-guide/ai-lab.md). A
  person can be asked first, or take over at any time. Off by default.
- **Secure defaults:** 127.0.0.1 until you choose; roles, two-factor sign-in, LDAP / AD, OIDC with rules
  for who may sign in, TLS.
- **Automation:** REST API with OpenAPI, Prometheus metrics, Syslog; notifications by webhook or e-mail,
  through Microsoft 365 without a password too.
- **Many nodes:** a LAN cluster in one table, verified one-click updates, fleet updates.

![The dashboard: mappings with their serial port, network address, state, clients and traffic](docs/screenshots/02-dashboard.png)

## Install

| System | Command |
|---|---|
| Windows 10/11, Server 2016+ | `winget install haliskilic.ser2netweb` or the [`.exe`](https://github.com/haliskilic/ser2netweb/releases/latest) (`--install-service`) |
| Windows, Scoop | `scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket`, then `scoop install haliskilic/ser2netweb` |
| macOS, Linux (Homebrew) | `brew trust haliskilic/tap`, then `brew install haliskilic/tap/ser2netweb` |
| Docker (amd64, arm64, arm/v7) | `docker compose up -d` (set `devices:` and `ports:` in [docker-compose.yml](docker-compose.yml) first) |
| Any OS with Python 3.10+ | `pipx install ser2netweb` |

Debian, Ubuntu, 64-bit Raspberry Pi OS (APT):
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update && sudo apt install ser2netweb && sudo systemctl enable --now ser2netweb
```
Fedora, RHEL, AlmaLinux, Rocky 8+ (DNF; openSUSE's zypper: [docs/PACKAGES.md](docs/PACKAGES.md)):
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb && sudo systemctl enable --now ser2netweb
```
Signing key: `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`. Chocolatey, AUR, Snap, the
standalone binaries: [every way to install](https://haliskilic.github.io/ser2netweb/#install).

## First run in 3 steps

1. **Start it:** `ser2netweb` asks on the console for the web UI's address and port; the packages
   and the Linux and macOS services start on `127.0.0.1:8080` without asking, the Windows service asks once
   while it is installed ([serial ports on Linux](docs/LINUX-SERIAL.md)).
2. **Open the web UI** and set the admin password on the first screen.
3. **Add a mapping:** a serial port (`COM3`, `/dev/ttyUSB0`), its baud rate and a TCP port such as
   `4001`. The device is now at `HOST:4001` for any program that opens a TCP connection.

## Learn more

[Use cases](https://haliskilic.github.io/ser2netweb/#use-cases) · [Comparison with ser2net, socat,
com0com and device servers](https://haliskilic.github.io/ser2netweb/#compare) · [FAQ](https://haliskilic.github.io/ser2netweb/#faq) ·
[Documentation](https://haliskilic.github.io/ser2netweb/docs/) ([docs/README.md](docs/README.md), the
[guide](docs/user-guide/index.md)) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

## License

[GNU AGPL-3.0](LICENSE), or a [commercial license](COMMERCIAL_LICENSE.md) for closed-source products,
devices and SaaS; the `ser2netweb-can` client is MIT. Contributions: a one-time
[CLA](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823). © 2026 Halis KILIÇ ·
[Sponsor](https://github.com/sponsors/haliskilic) · [Buy me a coffee](https://buymeacoffee.com/haliskilic)

> **Not the classic ser2net:** ser2netweb (named `ser2net` up to 2.9.x) is an independent Python project,
> not affiliated with or derived from Corey Minyard's [ser2net](https://github.com/cminyard/ser2net), whose
> configuration files it can import. Its commercial license covers only this project.
