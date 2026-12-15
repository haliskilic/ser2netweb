<!-- ser2netweb — README (English). Türkçe (default): README.md -->

**🌐 [Türkçe](README.md) · [English](README.en.md)**

# ser2netweb

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](LICENSE) [![Commercial license](https://img.shields.io/badge/Commercial-license%20available-green.svg)](COMMERCIAL_LICENSE.md) [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/haliskilic)

**Serial ports on the network, managed from a web page.** A cross-platform (Windows + Linux),
pure-Python serial-to-network bridge with a web UI, a REST API and a LAN cluster; since 3.2
it shares CAN buses too.

![Dashboard: mappings, live status, search and bulk actions, the LAN cluster panel](docs/screenshots/02-dashboard.png)

## 📌 What it is

Industrial devices, PLCs, instruments, GPS receivers, modems and console ports usually speak
serial (RS-232/485, USB-serial). ser2netweb bridges each serial port to a TCP or UDP
endpoint, so any computer on the network can reach it: raw, telnet, RFC 2217 or as a Modbus
RTU↔TCP gateway. You set it up in a password-protected web UI or through its REST API, and the
nodes of one LAN show all their mappings in one table. Since 3.2 a USB-CAN adapter is shared
the same way, as a CAN bus that developers' PCs use over the network.

Typical uses: dozens of USB-serial devices of one server for networked applications, SCADA /
Modbus-RTU devices for remote clients, device consoles (switches, routers, embedded boards)
over the network, a lab's CAN bus for the developers' PCs.

> **ser2netweb** (named ser2net up to 2.9.x) is an independent Python project. It is not
> affiliated with or derived from Corey Minyard's GPL-2.0 [ser2net](https://github.com/cminyard/ser2net),
> whose classic configuration files it can import, and its commercial license covers only
> this project.

## ✨ Features at a glance

One line per feature; each group links to its details in the [guide](docs/GUIDE.md).

**Serial ↔ network** · [details](docs/GUIDE.md#serial-and-network)
- **Modes:** TCP server, TCP client (connect-out, with failover), UDP (reply address, extra
  targets, broadcast) and serial↔serial bridges; optional TLS per TCP mapping.
- **Protocols:** raw, telnet (8-bit clean), RFC 2217 (live baud, parity and flow control
  changes from the client, BREAK) and a Modbus RTU↔TCP gateway.
- **Serial settings:** any baud rate, data and stop bits, parity, flow control, RTS / DTR on
  open, RS-485 auto-RTS (Linux).
- **Ports:** a live port list with stable `/dev/serial/by-id` names, a device found by its
  USB identity, port locking (flock, exclusive open, UUCP lock files).
- **Recovery on its own:** a missing device or a busy listener is retried, with the reason
  on the dashboard; TCP keepalive drops dead peers; idle and maximum connection time limits.
- **Access:** IPv4 and IPv6, allowed IPs per mapping, priority clients, max connections,
  kick-old-user, read-only, banner.
- **Sharing a device:** packed frames, one writer with read-only listeners, the port opened
  only while a client is connected, port pools (the classic ser2net's rotators).
- **Virtual COM port on the client** (pySerial, ttynvt, socat, com0com): [VIRTUAL-COM](docs/VIRTUAL-COM.md).
- **Moving from the classic ser2net:** imports `ser2net.yaml` / `ser2net.conf` with a
  preview: [MIGRATING-FROM-SER2NET](docs/MIGRATING-FROM-SER2NET.md).

**Web UI** · [details](docs/GUIDE.md#web-ui), [usage](docs/GUIDE.md#usage)
- Dozens of mappings on one screen: live status, search, filters, bulk start / stop, copy.
- An in-browser serial console (xterm.js) and a live hex view of both directions.
- Turkish and English; settings, backups and export / import in the browser.
- Changes of mappings and CAN buses are live until saved as default: a badge, the
  differences from the default, *Save as default* and *Back to default* (3.4).

**REST API** · [details](docs/GUIDE.md#rest-api)
- JSON at `/api/v1` with bearer tokens (roles, expiry, personal tokens), OpenAPI 3.0, JSON
  merge patch, a bulk import with a dry run.

**LAN cluster** · [details](docs/GUIDE.md#rest-api-and-lan-cluster), [security](docs/GUIDE.md#lan-cluster)
- Nodes find each other (signed UDP broadcast) and show every node's mappings in one table;
  start, stop and edit a peer's mappings; manual peers for routed networks.

**Monitoring and traces** · [details](docs/GUIDE.md#monitoring-and-traces)
- Traffic traces and timed recordings per mapping, Prometheus `/metrics`, an audit log, a live
  log, In / Out / dropped counters.

**Notifications** · [details](docs/GUIDE.md#notifications)
- Webhook (JSON, Slack, Teams, Discord, Telegram) and e-mail: a device lost or back, no data,
  a link down, a node offline, a certificate about to expire, the clock stepped and more.

**Updates (3.3)** · [details](docs/GUIDE.md#updates)
- A daily check for a new release, shown to admins with the command for this kind of
  install; from GitHub or a network folder / LAN mirror; on by default, switched off in
  Settings ([what it sends](docs/PRIVACY.md#what-leaves-the-host)).
- One click installs it where the install can update itself (the Windows exe and service,
  the Linux binary, pip): downloaded, checked against GitHub's checksums and attestations,
  and, for a service, rolled back when the new version does not run as the one before.
- [Fleet updates](docs/GUIDE.md#fleet-updates) (3.5): one page shows and updates this node,
  the LAN cluster's and remote nodes (added by address and a scoped token, their certificate
  pinned): check, approve, install, or roll out one node first and stop at a failure.

**Modbus and MQTT** · [details](docs/GUIDE.md#modbus-and-mqtt), [reference](docs/MODBUS-MQTT.md)
- **Modbus gateway:** several Modbus/TCP masters on one RTU bus, a `0x0B` exception for a
  slave that doesn't answer, read-only, a unit map.
- **Edge mode:** Modbus points polled and published to MQTT or as a Sparkplug B edge node;
  writes from MQTT with limits, pulses and fail-safe values.
- **MQTT publishing** of serial lines: TLS, MQTT 5, retained data, writes on `<topic>/tx`, a
  poll string.

**Security and accounts** · [details](docs/GUIDE.md#security-and-accounts), [security](docs/GUIDE.md#security)
- The UI on 127.0.0.1 by default; passwords (scrypt), two-factor sign-in (TOTP), CSRF, sign-in
  limits, admin TLS (uploaded or self-signed), TLS per mapping with client certificates.
- Roles `admin` / `operator` / `viewer`; LDAP / Active Directory and OIDC single sign-on
  ([SSO](docs/SSO.md)); behind a [reverse proxy](docs/REVERSE-PROXY.md).

**CAN buses (3.2)** · [details](docs/GUIDE.md#can-buses), [CAN guide](docs/CAN.md)
- USB-CAN adapters (SocketCAN on Linux, Kvaser CANlib on Windows) shared over the network: a
  live trace, sending under locks, a diagnosis, bit timing, DBC signals, a rest-bus
  simulation, alerts, MQTT, recordings and replay.
- The `ser2netweb-can` client (MIT, on PyPI): candump- and cansend-like commands, a
  python-can interface, vcan and Kvaser bridges; socketcand, SLCAN, cannelloni and pcapng
  services; the adapter lent over USB/IP.
- Checked on two Kvaser Leaf v3 (Linux and Windows): classic CAN 10 kbit/s – 1 Mbit/s, CAN FD
  up to 1 Mbit/s / 8 Mbit/s ([results](docs/CAN.md#the-kvaser-leaf-v3-in-practice)).

**Traffic history and replay (3.6)** · [details](docs/GUIDE.md#traffic-history), [privacy](docs/PRIVACY.md)
- Every mapping and CAN bus keeps a circular, hash-chained history of its sessions, events
  and traffic (100 MB a line by default): filter and search it, see Modbus decoded, download
  it (text, CSV, pcapng, candump, BLF …), read it across the cluster and the fleet, and send
  it on to a folder, SFTP, FTPS, SMB, WebDAV or S3.
- Play a range back as a virtual device on a TCP port (timed, or request/response), or a
  CAN bus's frames to the bus.
- [Change history](docs/GUIDE.md#change-history): every configuration version, who changed
  what, and a restore of one mapping or CAN bus.
- [Console commands and sequences](docs/GUIDE.md#console-commands-and-sequences) that run on
  the server (and XMODEM / YMODEM), [alerts on traffic content](docs/GUIDE.md#content-alerts),
  and the [bootloader environment](docs/GUIDE.md#bootloader-environment) of U-Boot boards
  (preview).

**Packaging and platforms** · [details](docs/GUIDE.md#packaging-and-platforms)
- Windows and Linux binaries, `.deb` / `.rpm` and signed APT / DNF repositories, winget,
  Scoop, Chocolatey, Homebrew, AUR, Snap, PyPI and Docker (amd64, arm64, arm/v7); from source
  offline on Python 3.10–3.15.

## 🚀 Install

One block per platform; every way, what it installs and where it keeps its data:
[Install & run](docs/GUIDE.md#install--run).

**Windows** (10/11, Server 2016 or newer):
```powershell
winget install haliskilic.ser2netweb        # or Scoop / Chocolatey, see the guide
ser2netweb                                  # the first run asks for the web UI's address
```
Or the standalone `ser2netweb-windows-x64.exe` from [GitHub Releases](https://github.com/haliskilic/ser2netweb/releases).
As a service (elevated prompt): `ser2netweb-windows-x64.exe --install-service`; the firewall
rule and upgrades: [docs/WINDOWS.md](docs/WINDOWS.md).

**Debian, Ubuntu, Raspberry Pi OS (64-bit)**, from the APT repository:
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update
sudo apt install ser2netweb
sudo systemctl enable --now ser2netweb             # installing it doesn't start it
```

**Fedora, RHEL, AlmaLinux, Rocky 8+, openSUSE**, from the DNF / zypper repository:
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb
# openSUSE
sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc
sudo zypper addrepo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo zypper refresh
sudo zypper install ser2netweb
sudo systemctl enable --now ser2netweb             # installing it doesn't start it
```
The repositories are signed with the key `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`;
accept it only with this fingerprint. Updating, removing and the checks:
[docs/PACKAGES.md](docs/PACKAGES.md).

**Any Linux with glibc ≥ 2.28** (x86_64, arm64): the standalone binary as a systemd service.
Download `ser2netweb-linux-x64` (or `-arm64`), `ser2netweb-standalone.service`,
`ser2netweb-install.sh` and `SHA256SUMS` of a release into one folder, then:
```bash
sudo sh ser2netweb-install.sh                         # the web UI on 127.0.0.1:8080
sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080   # or on the network (use TLS there)
```
<details><summary>The same by hand</summary>

```bash
sudo install -m 0755 ser2netweb-linux-x64 /usr/local/bin/ser2netweb
sudo useradd --system --user-group --home-dir /var/lib/ser2netweb -M -s /usr/sbin/nologin ser2netweb
sudo cp ser2netweb-standalone.service /etc/systemd/system/ser2netweb.service
sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
```
</details>

**Docker** (amd64, arm64, arm/v7):
```bash
docker compose up -d        # edit `devices:` and `ports:` in docker-compose.yml first
```
The image is `ghcr.io/haliskilic/ser2netweb:latest` (or `:3.6`, `:3.6.0`), also on Docker
Hub as `haliskilic/ser2netweb`; `docker run`, devices and ports: [docs/DOCKER.md](docs/DOCKER.md).

**macOS, Arch, Snap, pip:**
```bash
brew trust haliskilic/tap && brew install haliskilic/tap/ser2netweb   # macOS, Linux
yay -S ser2netweb-bin                                                 # Arch Linux (AUR)
sudo snap install ser2netweb                                          # Snap: USB serial adapters
pipx install ser2netweb                                               # any OS, Python 3.10+
```
Each needs a step more for its service or interfaces: see
[Homebrew](docs/GUIDE.md#homebrew-macos-linux), [AUR](docs/GUIDE.md#arch-linux-aur),
[Snap](docs/GUIDE.md#snap) and [pipx / pip](docs/GUIDE.md#pipx--pip).

**From source** (any OS and CPU, offline; Python 3.10+ with pip):
```bash
git clone https://github.com/haliskilic/ser2netweb.git && cd ser2netweb
python3 ser2netweb.py            # or: ./start.sh; on Windows: start.bat
```

## ▶️ Quick start

1. **Start it.** The first start asks on the console which address and port the web UI
   listens on (default port 8080); a service listens on `127.0.0.1:8080`.
2. **Open the web UI** and set the admin password on the first screen. No browser at hand:
   `ser2netweb --set-password admin`.
3. **+ Add mapping:** pick the serial port (`COM3`, `/dev/ttyUSB0`, …) and its baud rate, give
   it a TCP port such as 4001 and save. The device is now at `HOST:4001`.

On Linux the account that opens the ports needs their group (`dialout`; `uucp` on Arch). The
packages and service units set that up; for your own account:
`sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"`, then log out and in
([docs/LINUX-SERIAL.md](docs/LINUX-SERIAL.md)). On a network address, turn on TLS
(Settings → Admin TLS): see [Security](docs/GUIDE.md#security).

## 💡 Examples

**A mapping through the REST API** (the token from Settings → REST API token):
```bash
TOKEN="s2n_..."
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"PLC-1","kind":"net","serial":{"port":"/dev/ttyUSB0","baudrate":9600},
       "network":{"mode":"server","bind_ip":"0.0.0.0","port":4001}}' \
  http://HOST:8080/api/v1/mappings
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/status
```

**Talking to the device** over a `raw` mapping, or as a local serial port:
```bash
nc HOST 4001                                    # raw (telnet HOST 4001 for a telnet mapping)
sudo socat -d -d PTY,link=/dev/ttyV0,raw,echo=0,user="$USER",group=dialout,mode=660 TCP:HOST:4001
```

**pySerial** on an `rfc2217` mapping, which takes the baud rate and parity from the client:
```python
import serial
ser = serial.serial_for_url("rfc2217://HOST:4001", baudrate=19200, timeout=1)
ser.write(b"hello")            # travels to the remote serial device
ser.baudrate = 115200          # applied on the remote port over RFC2217
```
A COM port on Windows (com0com + hub4com) and more: [docs/VIRTUAL-COM.md](docs/VIRTUAL-COM.md).

**A CAN bus from a developer PC** with the `ser2netweb-can` client (token: Settings → Access
tokens; `lab-can` is the bus's name):
```bash
pip install "ser2netweb-can[python-can]"
export SER2NETWEB_URL=https://lab-pc:8080 SER2NETWEB_TOKEN=s2n_...
ser2netweb-can dump lab-can --filter 7E8:7F8          # candump -L lines
ser2netweb-can send lab-can 123#DEADBEEF
```

**python-can** through the same client:
```python
import can
bus = can.Bus(interface="ser2netweb", channel="lab-can")   # url, token: the variables above
bus.send(can.Message(arbitration_id=0x123, data=[0xDE, 0xAD, 0xBE, 0xEF], is_extended_id=False))
print(bus.recv(timeout=1))
```
Wireshark, can-utils over `vcan`, CanKing, Zephyr, lending the adapter over USB/IP:
[docs/CAN.md](docs/CAN.md).

## 📚 Documentation

| Guide | What it covers |
|---|---|
| [docs/README.md](docs/README.md) | documentation index (English and Turkish) |
| [docs/GUIDE.md](docs/GUIDE.md) ([Türkçe](docs/tr/REHBER.md)) | everything in detail: [features](docs/GUIDE.md#features), [requirements](docs/GUIDE.md#requirements), [every install](docs/GUIDE.md#install--run), [usage](docs/GUIDE.md#usage), [REST API](docs/GUIDE.md#rest-api), [security](docs/GUIDE.md#security), [running as a service](docs/GUIDE.md#run-as-a-service), [ports below 1024](docs/GUIDE.md#ports-below-1024), [files](docs/GUIDE.md#configuration--state-files), [testing](docs/GUIDE.md#testing) |
| [docs/CAN.md](docs/CAN.md) | CAN buses: requirements, set-up, shared and exclusive mode, client recipes, troubleshooting |
| [docs/DOCKER.md](docs/DOCKER.md) | Docker and compose: devices, ports, volumes, upgrades |
| [docs/WINDOWS.md](docs/WINDOWS.md) | the Windows service, firewall, package managers, SmartScreen |
| [docs/PACKAGES.md](docs/PACKAGES.md) | the APT, DNF and zypper repositories |
| [docs/LINUX-SERIAL.md](docs/LINUX-SERIAL.md) | Linux serial ports: groups, udev rules, stable names, Raspberry Pi UARTs |
| [docs/MODBUS-MQTT.md](docs/MODBUS-MQTT.md) | MQTT topics, Modbus points and Sparkplug B, in tables |
| [docs/SSO.md](docs/SSO.md) | LDAP / Active Directory and OIDC sign-in |
| [docs/REVERSE-PROXY.md](docs/REVERSE-PROXY.md) | nginx, Apache, Caddy, Traefik and IIS in front of the UI |
| [docs/MIGRATING-FROM-SER2NET.md](docs/MIGRATING-FROM-SER2NET.md) | moving from the classic ser2net |
| [docs/VIRTUAL-COM.md](docs/VIRTUAL-COM.md) | virtual COM / tty ports on the client |
| [docs/PRIVACY.md](docs/PRIVACY.md) | what is kept where and for how long |
| [docs/maintainers/SIGNING.md](docs/maintainers/SIGNING.md) | code signing of the Windows exe |
| [docs/maintainers/PACKAGING.md](docs/maintainers/PACKAGING.md) | packaging for a Linux or BSD distribution |

Changes: [CHANGELOG.md](CHANGELOG.md) · contributing: [CONTRIBUTING.md](CONTRIBUTING.md).

## ⌨️ Command-line options

`ser2netweb [options]`, `python3 ser2netweb.py [options]` or `ser2netweb-windows-x64.exe
[options]`; `--help` lists them:

| Option | What it does |
|---|---|
| `--data-dir DIR` | where `config.json`, backups, logs and traces live ([the default of each install](docs/GUIDE.md#command-line-options)) |
| `--config FILE` | a `config.json` elsewhere; its folder is the data directory then |
| `--reconfigure` | ask again for the web UI's address and port, then start |
| `--online`, `--no-bootstrap` | source installs: let the dependency bootstrap use PyPI, or skip it |
| `--version`, `--about`, `--licenses` | the version; the components and where each is loaded from; the licence texts |
| `--healthcheck` | exit 0 when this data directory's running instance answers on `/healthz` |
| `--set-password USER` | set a local account's password (an admin account if new), sign it out, turn its two-factor sign-in off |
| `--sign-out-all` | end every web UI session |
| `--reload` | have the running instance apply `config.json` again |
| `--check-update` | look for a newer release now and say how to update this install (exit 0: up to date, 2: newer) |
| `--make-update-mirror DIR`, `--version X` | fill a folder with the latest release (or X) from GitHub, checked, for nodes that update from it |
| `--update`, `--version X`, `--from DIR`, `--yes` | download, verify and install a newer release where this install updates itself (the Windows exe and service, the Linux binary, pip); `--from DIR`: from a folder, `--yes`: without asking |
| `--install-service`, `--uninstall-service`, `--service-name NAME`, `--allow-unsafe-location` | the Windows service ([docs/WINDOWS.md](docs/WINDOWS.md)) |

Environment variables (`SER2NETWEB_BIND_IP`, `SER2NETWEB_PORT`, …):
[the guide](docs/GUIDE.md#environment-variables).

## 📜 License

ser2netweb is **dual-licensed**: [GNU AGPL-3.0](LICENSE), or a **commercial license** for
closed-source products, devices or SaaS without the AGPL-3.0 obligations
([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md), **mail@haliskilic.com.tr**). The CAN client
`ser2netweb-can` is MIT. Bundled components keep their own licenses
([THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)); the source link of a modified version and
the rest: [the guide](docs/GUIDE.md#license). Vulnerabilities: [SECURITY.md](SECURITY.md).
Contributions are welcome, with a one-time
[Contributor License Agreement](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823).

Copyright © 2026 Halis KILIÇ.

## ❤️ Support the project

If ser2netweb is useful to you, please consider **[sponsoring my work on GitHub Sponsors ❤️](https://github.com/sponsors/haliskilic)** — sponsorships pay for test hardware and the time to keep the project maintained.
No GitHub account? You can also **[buy me a coffee ☕](https://buymeacoffee.com/haliskilic)**.

Roadmap: [`ROADMAP.md`](ROADMAP.md) · Türkçe: [`README.md`](README.md)
