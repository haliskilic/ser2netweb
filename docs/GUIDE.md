<!-- ser2netweb — the guide (English). Türkçe: docs/tr/REHBER.md -->

**🌐 [Türkçe](tr/REHBER.md) · [English](GUIDE.md)**

# ser2netweb guide

Everything about ser2netweb in one place: every feature in detail, every way to install and
run it, the web UI, the REST API, security, running it as a service and the files it keeps.
The [README](../README.en.md) is the short introduction. The topic guides next to this one
go deeper where this guide links to them: [CAN buses](CAN.md), [Docker](DOCKER.md),
[Windows](WINDOWS.md), [package repositories](PACKAGES.md),
[Linux serial ports](LINUX-SERIAL.md), [MQTT, Modbus and Sparkplug B](MODBUS-MQTT.md),
[LDAP / AD and OIDC](SSO.md), [reverse proxy](REVERSE-PROXY.md),
[moving from the classic ser2net](MIGRATING-FROM-SER2NET.md),
[virtual COM ports](VIRTUAL-COM.md), [privacy](PRIVACY.md), [code signing](maintainers/SIGNING.md),
[packaging for a distribution](maintainers/PACKAGING.md).

## Contents

- [Screenshots](#screenshots) · [Purpose](#purpose)
- [Features](#features): [serial and network](#serial-and-network) ·
  [Modbus and MQTT](#modbus-and-mqtt) · [web UI](#web-ui) ·
  [monitoring and traces](#monitoring-and-traces) · [notifications](#notifications) ·
  [security and accounts](#security-and-accounts) ·
  [REST API and LAN cluster](#rest-api-and-lan-cluster) · [CAN](#can) ·
  [packaging and platforms](#packaging-and-platforms)
- [Requirements](#requirements)
- [Install & run](#install--run): [standalone binary](#standalone-binary-nothing-else-to-install) ·
  [winget, Scoop, Chocolatey](#windows-package-managers-winget-scoop-chocolatey) ·
  [.deb / .rpm](#linux-packages-deb--rpm) ·
  [apt, dnf, zypper](#package-repositories-apt-dnf-zypper) · [pipx / pip](#pipx--pip) ·
  [Homebrew](#homebrew-macos-linux) · [AUR](#arch-linux-aur) · [Snap](#snap) ·
  [command-line options](#command-line-options) ·
  [environment variables](#environment-variables) ·
  [offline install](#offline-install-no-internet-machine) ·
  [upgrading a source install](#upgrading-a-source-install) · [Docker](#docker) ·
  [moving from the classic ser2net](#moving-from-the-classic-ser2net)
- [Usage](#usage): [serial ports shared with other programs](#serial-ports-shared-with-other-programs-linux)
- [Live and default settings](#live-and-default-settings)
- [Traffic history of serial and network lines](#traffic-history-of-serial-and-network-lines):
  [what is recorded](#what-is-recorded) ·
  [replay as a virtual device](#replay-as-a-virtual-device)
- [Console commands and sequences](#console-commands-and-sequences)
- [Change history](#change-history)
- [Content alerts](#content-alerts)
- [Bootloader environment](#bootloader-environment)
- [CAN buses](#can-buses)
- [Traffic history](#traffic-history): [other nodes and All
  history](#other-nodes-and-all-history)
- [REST API](#rest-api)
- [Security](#security): [LAN cluster](#lan-cluster) · [upgrading a cluster](#upgrading-a-cluster)
- [Run as a service](#run-as-a-service): [upgrading from 2.9.x](#upgrading-from-29x) ·
  [ports below 1024](#ports-below-1024) ·
  [several instances on one machine](#several-instances-on-one-machine) ·
  [time synchronisation](#time-synchronisation)
- [Updates](#updates)
- [Configuration & state files](#configuration--state-files)
- [Testing](#testing) · [License](#license)

---

## Screenshots

**Dashboard — mappings, live status, search and bulk actions, the LAN cluster panel:**

![Dashboard](screenshots/02-dashboard.png)

**LAN cluster — every node's mappings in one table; per-node health + remote start/stop:**

![Cluster](screenshots/06-cluster.png)

**CAN bus — live trace, error counters and bus load; identifiers, signals, diagnosis and bit timing in tabs:**

![CAN bus](screenshots/can-02-trace.png)

| Add mapping (all serial/network options) | In-browser serial console, hex view |
|---|---|
| ![Mapping form](screenshots/03-add-mapping.png) | ![Console](screenshots/05-console.png) |

| Settings → Notifications | Login |
|---|---|
| ![Settings](screenshots/04-settings.png) | ![Login](screenshots/01-login.png) |

---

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

**Guides** (in `docs/`): [Docker](DOCKER.md) · [Windows](WINDOWS.md) ·
[Linux package repositories](PACKAGES.md) ·
[Linux serial ports](LINUX-SERIAL.md) · [CAN buses](CAN.md) ·
[reverse proxy](REVERSE-PROXY.md) ·
[MQTT, Modbus points and Sparkplug B](MODBUS-MQTT.md) ·
[LDAP / AD and OIDC sign-in](SSO.md) ·
[moving from the classic ser2net](MIGRATING-FROM-SER2NET.md) ·
[virtual COM ports on the client](VIRTUAL-COM.md) · [privacy](PRIVACY.md) ·
[code signing](maintainers/SIGNING.md) ·
[packaging for a distribution](maintainers/PACKAGING.md).

---

## Features

### Serial and network

- **Transports:** TCP **server** (listen), TCP **client** (connect-out), **UDP**, and
  **serial↔serial** bridging; optional per-mapping **TLS** for TCP bridges (client
  certificates, server checks by CA file or fingerprint: see Security). UDP sends the
  device's output to the sender of the last datagram from an allowed IP, or always to a
  fixed reply address (**Reply to IP** and **Reply to port**); a **peer timeout** forgets a sender that went quiet.
  **Also send the device's output to** lists more destinations (`udp_targets`, `IP:port`)
  that always get it, whoever sends and before anyone has: an NMEA 0183 feed to UDP 10110
  on a LAN's broadcast address (with **Allow broadcast**, `udp_broadcast`), a multicast
  group, several hosts.
  Datagrams wait for the serial port in a queue of at most 64 KiB: what a sender faster
  than the line sends beyond that is dropped, counted and logged. UDP is always raw (a
  stored `telnet` is read as `raw`, which is what it always did) and has no connections a
  close-on string could close. A setting that does nothing — this one, MQTT on a
  serial↔serial bridge, MQTT on a Modbus gateway without poll points — is logged when the
  mapping starts and shown in its edit form and in the REST API's `warnings`.
- **Protocols:** `raw`, `telnet` (8-bit clean), `rfc2217` (remote live changes to
  baud/parity/data bits/stop bits/flow control), `modbus` (RTU↔TCP gateway). An RFC 2217
  request the port can't carry out (a malformed or reserved value, or one the serial port
  refuses) is answered with the current setting, as RFC 2217 says, and leaves the port as
  it was; the client stays connected. An RFC 2217 client also stays connected while a lost
  serial port is reopened, and the reopened port gets its settings; optionally the port
  returns to the mapping's settings when the client leaves (see
  [`docs/VIRTUAL-COM.md`](VIRTUAL-COM.md)). A telnet or RFC 2217 subnegotiation longer
  than 1 KiB (real ones are a few bytes) ends that client's session, and the log says why.
  **Serial BREAK:** a telnet client's BREAK (IAC BRK: PuTTY's *Special Command → Break*,
  `send brk` in telnet) and an RFC 2217 client's (SET-CONTROL BREAK on/off, or IAC BRK)
  reach the serial line after the data sent before them (a telnet BREAK lasts 0.25 s); a
  read-only mapping sends none, and a BREAK an RFC 2217 client leaves on is turned off when
  it disconnects. Raw TCP has no in-band BREAK. Commands keep their order with the data:
  what a client sends before an RFC 2217 setting change goes out at the old setting. An
  RFC 2217 client is also answered on SIGNATURE (`ser2net`, or the mapping's **RFC 2217
  signature**), on the BREAK / DTR / RTS and inbound flow control queries and on the
  line/modem state masks; flow control is one mode at a time. An unsupported telnet option
  is refused each time it is asked for.
- **Client-side virtual COM:** recipes to surface a remote port as a local `COMx`/`tty`
  (pySerial `rfc2217://`; Linux ttynvt for an rfc2217 mapping, `socat` for a raw one;
  Windows com0com + hub4com's `com2tcp-rfc2217.bat`, HW VSP3) — see
  [`docs/VIRTUAL-COM.md`](VIRTUAL-COM.md).
- **Full serial config:** baud (incl. custom), data/stop bits, parity, flow control
  (none/RTS-CTS/XON-XOFF/DSR-DTR), RTS/DTR on open, port locking, and RS-485 hardware
  auto-RTS (Linux `TIOCSRS485`: enable + pre/post-TX delays + RTS-during-TX level). RTS or
  DTR set to `on` / `off` is in that state from the moment the port opens (`keep` leaves
  the driver's default, on). On Windows a line set to `off` therefore never pulses; on
  Linux the kernel itself raises DTR and RTS when a port is opened, so `off` only shortens
  that pulse and can't keep a board that resets on DTR (an Arduino) from resetting at each
  open. A setting the port doesn't take (RS-485 on most USB adapters, RTS/DTR on a port
  without modem lines) doesn't stop the port from opening: the dashboard shows it under the
  mapping's state and the mapping's log says it once, and a refused RS-485 mode is switched
  off again so later changes of the port's settings (an RFC 2217 client's baud rate) work.
- **Port locking (Linux, macOS):** **Lock the port (flock)**, on by default, keeps out other
  ser2netweb mappings and programs that lock a port the same way (picocom, tio, miniterm), but
  not minicom, programs that use no lock (`cat`, `stty`, scripts), a login prompt or
  ModemManager. Two options, off by default, keep out more, as classic ser2net did:
  **Keep other programs out while the port is open** (`TIOCEXCL`: another program's open
  fails as busy, except for root's), and **Don't open a port another program has locked
  with a UUCP lock file** (minicom, cu: `LCK..` files in `/run/lock` or `/var/lock`, only
  read; ser2netweb makes none and never removes one; the dashboard names the program). On
  Windows a port is always open in one program only, and these do nothing. In Docker a port
  passed with `--device` is a device node of the container's own, and a flock locks the
  node, so it isn't expected to keep out programs on the host (with `-v /dev:/dev` it is the
  host's node); `TIOCEXCL` holds for the port itself.
- **Live port list:** privilege-free. Every 2 s a cheap check tells whether a port came or
  went (Linux: the tty devices in sysfs and the `/dev/serial` links; Windows: the COM
  ports the registry lists), and the ports are enumerated again only then, when the UI or
  the API shows a list older than 2 s, and at least every minute. On Linux every port of a
  kernel serial driver is listed (`/proc/tty/drivers`), not only the names pyserial looks
  for, so a board's own UARTs are there too (`ttymxc*`, `ttyLP*` on i.MX, `ttyTHS*` on
  Jetson, `ttyPS*` on Zynq, `ttyMSM*`, `ttyMAX*`, a Raspberry Pi's `ttyS0` on kernels
  before 6.5, ...). The kernel's placeholder `ttyS` ports without hardware are hidden, and
  udev's names are shown and selectable: `/dev/serial/by-id` (by serial number: survives
  re-plugging, in any USB socket) and `/dev/serial/by-path` (by USB socket: right while
  the adapter stays in that socket). A by-id name is made from vendor, model and serial
  number, so identical adapters without a serial number of their own (CH340, most PL2303,
  clones that all carry one number) share one, which udev gives to one of them, and which
  one can change at a reboot or a re-plug: the *Detected serial ports* list marks such adapters
  (`same USB identity`, `by-id not unique`) and the form says so; bind those by USB
  socket. In the mapping form, ↻ next to Device lists the ports again without closing the
  form, and **Other device path…** takes a path that is not listed (a board's UART such as
  `/dev/ttymxc1`, an adapter not plugged in yet, a `\\.\` name on Windows); a configured
  link such as `/dev/serial0` is shown with the device it leads to
  (`/dev/serial0 → /dev/ttyS0`) and counts as that port in use. **IP picker** from the
  machine's own addresses (every interface, localhost, the LAN addresses of both families)
  or custom.
- **IPv4 and IPv6:** a mapping on `0.0.0.0` takes IPv4 clients only, one on `::` IPv6
  clients only (TCP and UDP, on Linux and Windows alike); **All interfaces (IPv4 + IPv6)**
  takes both (`"bind_ip": "0.0.0.0", "dual_stack": true` in `config.json` and the REST
  API; a release before 2.9 reads it as `0.0.0.0`). As each of `0.0.0.0` and `::` is one
  family, a mapping on one and another on the other can share a port. `::1` (IPv6
  localhost) is a bind IP like `127.0.0.1`. IPv6 addresses are written in brackets next
  to a port (`[::1]:4001`). A UDP mapping on `::` from an older release on Linux took
  IPv4 datagrams too: it comes up with `dual_stack` on, so it still does (the start-up log
  says so until the configuration is saved again), and so does one sent without
  `dual_stack` (a REST API script, an older cluster node).
- **Find a device by its USB identity:** tick the box in the mapping form and the adapter
  is bound by VID:PID (+ serial number), so re-plugging it as `ttyUSB1` or under another
  COM number still opens the right device. Identical adapters without a serial number of
  their own (CH340, most PL2303) and the channels of a multi-port chip (FT4232H) share one
  identity: of those the configured port is opened when it is one of them, else one no
  other mapping has open, and the dashboard says it had to guess. When the bound adapter is
  not there and its port is now another USB adapter, that one is not opened: the mapping
  shows `device missing` until the bound adapter is back or the mapping is bound to the new
  one (untick and tick the box again, then save).
- **A missing or busy serial device:** the mapping shows `device missing` while the device
  isn't there (unplugged, not enumerated yet) and `reconnecting` right after an open port
  went away or when it can't be opened for another reason; it is tried again every few
  seconds (at most about 10 s apart), and at once when the port list sees a new device (a
  re-plugged adapter is used within about 2 s). A mapping bound to a USB identity finds
  its device in that list instead of enumerating the ports at every retry. The log says
  the first failure and each change of the error, then the same error only every 15
  minutes with how many attempts failed since when, and once the port opens again how long
  it was down, instead of a line at every attempt (the same for a connect-out that keeps
  failing). `/api/v1/status` counts failed opens (`open_failures`) and losses of the open
  port (`device_lost`) apart; `reconnects` counts both, as before. Under the error the
  dashboard says what it means when it can (`hint` in `/api/v1/status`; `last_error` stays
  pyserial's text): for "Permission denied" the group the device belongs to, read from the
  device itself (`dialout`, `uucp` on Arch, …), and what is missing (the user is not in
  it, was added after ser2netweb started, the container lacks it: `--group-add <gid>`); for a
  port in use, which mapping has it open, or what kind of lock another program holds. The
  same `hint` names why the system refused a listener's port (below 1024 without
  `CAP_NET_BIND_SERVICE`, a port Windows keeps), in English in the REST API and in the
  page's language on the dashboard, where it replaces the general sentence.
- **Listeners come up on their own:** a mapping whose address can't be used when it
  starts (its IP is not assigned yet at boot, or the port is still taken) shows `error`
  with "retrying in N s" and is started again, at most 30 s apart, until it works (a Stop
  ends that). Its serial port and MQTT connection are opened only once its listener is up,
  so the retries don't touch the device.
- **Per-mapping access control:** allowed IP/CIDR list, **high-priority** client IPs
  (a priority client evicts the oldest when the port is full), max connections,
  kick-old-user (a new client evicts the oldest non-priority one, never a priority
  client: while only priority clients are connected it is refused), read-only, banner,
  open/close strings, `closeon` (a Modbus gateway uses no banner, open/close strings or
  `closeon`).
- **Connection lifecycle (per mapping, TCP):** **dead-peer detection via TCP keepalive**
  — a client or remote server that vanishes without a FIN/RST (power cut, cable pull,
  Wi-Fi/VPN/NAT drop) no longer stays `ESTABLISHED` forever: with the defaults (on ·
  60 s idle · 10 s interval · 3 probes) it is dropped within ~90 s and its slot freed —
  also while the device keeps sending (Linux `TCP_USER_TIMEOUT`). Plus a **connect
  timeout** for connect-out (default 10 s), an **idle timeout** and a **max connection
  time** (e.g. 24 h); every disconnect is logged with its reason. By default TCP clients
  stay connected while the serial device is unavailable (unplugged, reconnecting) and new
  ones are taken; what they send meanwhile is dropped and counted (`bytes_dropped`). With
  **Disconnect clients while the serial device is unavailable**
  (`network.disconnect_without_device`, raw / telnet / rfc2217, off by default) they are
  disconnected when the port goes away and new ones are turned away (after the short wait
  an RFC 2217 client gets, `options.rfc2217_net_timeout_s`) until it is back, so a poller,
  a SCADA master or a virtual-COM redirector sees the outage; a connect-out mapping then
  connects only while its port is open.
- **Sharing a device** (each off by default, per mapping):
  - **Packing** (raw protocol: TCP server, connect-out, UDP): the device's output is
    forwarded as frames instead of as it is read. A frame ends after **Packing gap (ms)**
    without a byte from the device (`options.pack_gap_ms`), with the **Packing delimiter**
    (`pack_delimiter`, bytes written like a poll string's: `\r\n`, `\x03`; the delimiter stays
    in its frame) or at the **Packing frame size** (`pack_max_bytes`; 4096 when it is 0),
    whichever comes first. A UDP mapping sends one datagram per frame, so a telegram or an
    NMEA sentence arrives whole. With a delimiter or a size but no gap, an unfinished frame
    goes out after 1 s without a byte, so nothing is held back for good. The console, the
    hex view, the trace and MQTT still get the data as it is read; a close-on string is
    looked for in the frames.
  - **One writer, read-only listeners:** with **Writer client IPs / CIDRs**
    (`network.writer_client_ips`, TCP server and UDP) only clients from those addresses
    send to the device; every other admitted client only receives its output. What a
    listener sends is dropped and counted (`bytes_dropped`), the mapping's log says so
    once per connection (once per address for UDP), and the dashboard marks the client
    (`listen_only` in the status). The allow-list, priority clients and **Read-only**
    (nobody writes) work as before, except that at **Max connections** a listener (with
    **Kick old client**, or as a priority client) only ever takes another listener's place,
    never a writer's; a telnet / RFC 2217 listener can't send a BREAK or change the line
    settings either. MQTT writes and the web console are not clients.
    Over UDP the device's output goes to the writer that sent last (or to the reply
    address): a listener's datagram does not make it the peer, so a listener can't take
    the output away from the writer; to give listeners the output, list them as UDP
    targets.
  - **Open the serial port only while a client is connected** (`network.open_on_connect`,
    TCP server, raw / telnet / rfc2217): the mapping listens with the port closed (the
    dashboard says *waiting for a client*, `"waiting": true` in the status), opens it for
    the first client (taken once the port is open, so what it sends first is not lost; a
    port that can't be opened within `options.rfc2217_net_timeout_s` turns the client
    away; the mapping then stays *device missing* with the reason while it waits, and
    the notifications say *device lost* once and *device back* only after an open that
    works) and closes it **Keep the port open after the last client (s)**
    (`port_linger_s`, 2 by default) after the last one left, so another program can use
    the device in between. The open string then goes out at each of those opens, and RTS /
    DTR are set each time. The web console counts as a client; the hex view, MQTT and the
    poll string do not open the port.
  - **Port pools** (classic ser2net's rotators; **Settings → Port pools**, `pools` in
    `config.json`): one listening TCP port for several mappings. A mapping joins by the
    pool's name (**Port pool**, `network.pool`: TCP server, raw / telnet / rfc2217, no
    TLS — a pool's port is plain TCP) and keeps its own port. Each client of the pool's
    port is handed to the first member with a free connection, in the order of the
    mappings (with `rotate`, starting after the member that got the last client, as
    ser2net does), and is that mapping's client from then on (its allow-list, protocol,
    banner, timers). A client that waits for a member's serial port to open (open on
    connect, RFC 2217) holds that member's connection meanwhile, so clients that connect
    together go to different members; a member whose port can't be opened in time hands
    its client on to the next one. Nobody is kicked for a pool's client; when every member
    is in use the client reads `Busy: every port of the pool is in use.` and is
    disconnected, which the pool counts (`refused`) and logs. The Settings panel and
    `GET /api/v1/pools` show each pool's state, its members and how many are in use. The
    pool listens on its own address: a member on 127.0.0.1 (say, for an SSH tunnel) is
    reached from the network through a pool on 0.0.0.0. Saving such a pool, or such a
    member, says so (Settings, the mapping form, `warnings` in the REST answer, all.log);
    it is not refused, and the member's allow-list still applies.
  - **Connect-out failover:** **Other targets** (`network.remote_targets`, up to 8
    `host:port` entries) are tried in order when the remote host can't be reached, each
    with the connect timeout; the link stays on the one that answered and goes on through
    the list (round to the first) when that one fails; when none answers the usual backoff
    applies. With **Back to the first target (s)** (`failover_return_s`, 5 to 86400) the
    first target is tried again on that interval while the link is elsewhere, and the link
    moves back once it answers (what is queued for the other one goes out first). The
    dashboard and `link_target` in the status name the target in use. With TLS, each
    target's certificate must name that target.

  An older release ignores these settings and leaves them (and `pools`) out when it saves
  `config.json` (`backups/` keeps the file as it was): after a downgrade the mappings run
  as they did before the settings existed — data as it arrives, every client writes, the
  port held open, no pool port, the remote host alone. The fleet view does not offer the
  fields for a mapping on a node that runs an older version.
- **Connect-out status:** a connect-out mapping's state stays the serial side's; its link
  to the remote server is shown next to it ("link down" with the reason, which the
  Problems filter counts; "connecting"), in `/api/v1/status` (`link`: `connecting` / `up`
  / `down`, `link_error`, `link_since`, `connect_failures`) and in the fleet view. A link
  closed and connected again at once (max connection time, idle timeout) is no outage.
- **Migrating from classic ser2net:** `ser2net.yaml` (4.x) and `ser2net.conf` (3.x) files
  import through Settings with a preview, which shows each mapping as it will be (enabled
  or disabled, TLS, any client or how many allowed, read-only) with its own warnings in
  its row; applying it writes the warnings to the log. Options without an equivalent are
  listed as warnings, and a connection that would be more open here (a gtlssh login, TLS
  client certificates without their `CA=` file on this host, TLS whose certificate is not on
  this host, a write-only device) comes in disabled; `ssl(clientauth,CA=...)` with the CA file
  here keeps checking client certificates (**Client CA certificate file**). ser2net's port locking carries over: 4.x `flock` (on by default) becomes **Lock
  the port** plus **Keep other programs out**, `uucplock` (on by default; 3.x always)
  **Don't open a port another program has locked**; one warning says what still differs
  (a mapping holds its port open from its start, and makes no lock files). Listen
  addresses keep their family (`ipv6,::1` stays `::1`, `ipv6` without an address is `::`,
  IPv6 only; `ipv6n4`, an IPv6 socket that takes IPv4 clients too, is **All interfaces
  (IPv4 + IPv6)**); an accepter with neither (`tcp,2000`), on which ser2net took IPv4 and IPv6
  clients, comes in on `0.0.0.0`, IPv4 only, and a warning names those to switch to **All
  interfaces (IPv4 + IPv6)**. An RFC 2217 connection's signature (4.x `signature`, 3.x
  `SIGNATURE`) becomes its **RFC 2217 signature**; `hangup-when-done` and `nobreak` are kept
  but have no effect here (the port stays open between connections), and the import says so.
  A UDP connection's fixed remote addresses (4.x `remaddr: !addr,port` and `connback`, 3.x
  `remaddr` with a port) become its UDP targets; `chardelay`, where the file sets it
  (`chardelay: true`, `chardelay-scale` / `-min` / `-max`, `sendon`) on a raw connection,
  becomes packing; a rotator becomes a port pool that rotates, with its TCP connections
  as members. Each of them has a note in the preview.
  Merging such a file again later takes only what the file says and keeps what was set on
  its mappings here (USB identity, RS-485, MQTT, Modbus points, a disabled mapping stays
  disabled; the RFC 2217 signature comes only with the first import); the bind IP, the
  allowed clients and read-only are taken from the file only when that is no more open than
  the mapping is, and TLS is never turned off: it never opens a mapping up, and the preview
  lists what each update changes and keeps.

### Modbus and MQTT

- **Modbus gateway:** bridges Modbus/TCP masters to serial Modbus/RTU slaves —
  multiple masters, transaction serialization on the shared bus + transaction-id
  integrity, and a `0x0B` (gateway-timeout) exception when an RTU slave doesn't answer
  within the response timeout, which starts once the request has gone out on the line
  (set in the mapping form's Options: 1 s by default, 0.01–60 s). A reply ends when it is
  as long as its header says (after 50 ms of silence for function codes whose header
  doesn't size the reply: FC8, FC43, user-defined ones), so the latency of USB adapters
  and the Windows clock don't cut replies. A reply has to answer its
  request (the same function or its exception, the byte count of the quantity read, a
  write's echo), and after a request that got no reply in time the gateway waits until the
  line has been quiet for 250 ms (at most the response timeout) before it sends the next
  one, so a late reply is dropped, and the late slave logged, instead of being handed to
  the next master or poll point. Bytes that are not the reply are dropped and show up in
  the trace as `ser>drop`, in the console and in the hex view. A broadcast (unit 0) write
  (FC5/6/15/16/22) goes on the bus and is answered, after a 200 ms turnaround (at most the
  response timeout), with the echo a slave would send; a read of unit 0 gets `0x0B` at once
  without reaching the bus.
  If the serial port goes away (a USB adapter unplugged), masters get `0x0A` (gateway path
  unavailable) at once meanwhile (so does a request waiting for its reply at that moment)
  and the port is reopened like any mapping's (state `reconnecting`, device lost/back
  notifications). Masters are admitted like other
  clients (allowed IPs, max connections, priority IPs, kick-old-user); a **read-only**
  gateway answers every request that is not a read (writes such as FC5/6/15/16/22/23,
  diagnostics that restart or silence a slave, unknown function codes) with exception
  `0x01` without putting it on the bus. Banner, open/close strings and `closeon` don't
  apply (they would break the Modbus framing).
  **Edge mode:** also polls coils and registers on an interval and publishes the decoded
  values to MQTT (bool, uint/int 16/32/64, float 32/64, text, a register's bit, scaling,
  word order: see Modbus points below); `"writable": true` points take values from MQTT
  (`<topic>/<point>/set`, one value for that point only: FC5 for a coil, FC6/FC16 for a
  holding register's own registers; a JSON list or other text gets `error: …` on
  `.../set/result`). A point on unit 0 is never read; a write to it is
  broadcast and not read back. The mapping form and the log warn about points on unit 0
  and on units 248–255, which a serial line reserves. **Read-only** refuses these writes
  too (`error: mapping is read-only`; a refused DCMD is logged), and the dashboard marks a
  mapping that takes MQTT writes with **CMD** (see Security: the broker decides who may
  send them). Points are read unit by unit, and each unit's health is followed: a unit
  that gives no reply to any of its points in 3 polls in a row (or whose serial port stays
  gone that long) is **offline**, logged once, and from then on polled with one point per
  cycle (each in turn), so it holds the bus for one response timeout per cycle; when it
  answers, all its points are read again. A slave exception (such as `0x02` for a register
  it doesn't have) is an answer; such a point is logged with its unit when it starts
  failing (at most once a minute) and when it reads again. Requests from Modbus/TCP
  masters are not affected. Each unit's state is in the status (REST API) and `/metrics`,
  the dashboard names the units that stopped answering, the **Modbus unit stopped
  answering** notifications (and answering again; off until ticked) report them, and plain MQTT can
  publish it, retained, to `<topic>/unit<N>/status` (`online` / `offline`; **Publish each
  unit's state** in the mapping form; it keeps the last state while the mapping is
  stopped, so read it together with `<topic>/status`). Optionally as a **Sparkplug B**
  edge node with one device per Modbus unit (`unit1`, …): NBIRTH/NDEATH with `bdSeq`,
  DBIRTH/DDATA with `seq`, writes via DCMD, rebirth via NCMD. An offline unit gets a
  DDEATH and is left out of the births; when it answers again it gets a DBIRTH with the
  values just read (a point whose read fails is sent as null in a birth, not with its old
  value). Data goes out only after the session's NBIRTH and DBIRTHs, each metric is
  stamped with the time it was read, and a value that stays NaN is sent once. `bdSeq`
  (Int64) continues across restarts (`data/sparkplug-bdseq.json`), so a host can tell the
  Will of a session cut off by a power loss from the new session. DDATA keeps the metric
  datatypes (the specification only advises against them, and older Tahu hosts and simple
  consumers rely on them). A **primary host ID** (optional) makes the node follow that
  host application's STATE (Sparkplug 3.0 `spBv1.0/STATE/<id>`, or the older
  `STATE/<id>`): the births go out only while it is online, and when it goes offline the
  node sends NDEATH and reconnects to wait for it. There is one broker per mapping (no
  broker list to walk; a DNS name or a virtual IP in front of redundant brokers gives
  basic failover), and nothing is stored for a host that is away (no store and forward). A
  command is written once, when it is published: a retained `/set` that the broker sends
  again after a reconnect, a restart or a configuration save is ignored (and logged)
  unless **Re-apply a retained /set after every connect** is ticked; a retained Sparkplug
  NCMD/DCMD is always ignored, an empty message (clearing a retained one) is not a
  command, and a command published while ser2netweb is not connected is not delivered later.
- **MQTT commands (edge mode):** writes from `/set` and Sparkplug DCMD are made one at a
  time, in the order they came, and take turns on the bus with the poll and the Modbus/TCP
  masters; the answers on `.../set/result` keep that order. At most 32 wait for the bus: a
  command beyond them gets `error: busy`, and one that waited more than 10 s for its turn
  is not written (`error: expired: …`). A `/set` over 64 KiB gets `error: too large: …`; a
  Sparkplug NCMD/DCMD over 256 KiB, a DCMD with more metrics than its device has points and
  an NCMD with more than 64 are ignored, and what a command leaves out (metrics that are not
  writable points of the device, nulls) is logged in one line, at most once a minute. A
  rebirth asked for less than 2 s after the last births goes out once those 2 s are up. The
  broker's own limits (Mosquitto `message_size_limit`) and ACLs remain the first guard.
  Answers go out at QoS 1 (or the mapping's QoS if higher), as `/set` is subscribed. A
  `/set` may also be JSON, `{"value": 25, "id": "abc"}` (the id is optional: a string of up
  to 64 characters or an integer); its answer is JSON too, `{"id": "abc", "ok": true,
  "value": 25}` with the value read back from the device (null if it can't be read), or
  `{"id": "abc", "ok": false, "error": "…"}`, while a plain value keeps the plain `ok` /
  `error: …`. A unit that doesn't answer a write gives `error: no reply from unit N within
  T s`. Sparkplug B: after every DCMD to a writable point the point is read back and sent
  in a DDATA, changed or not (also when the write was refused, or the slave answered with
  an exception), so the host sees how it went (not for a point on unit 0 or a write-only
  one, which are never read back); a unit that did not answer gets no DDATA, and once it
  gives no reply to 3 polls in a row it goes offline (DDEATH). A point can limit what MQTT may write to it (optional, in the points
  JSON): `"min"` and `"max"` (in the point's own units, as published) and `"allowed": [0,
  1, 2]` (`[true]` for a coil that may only be switched on); a value outside them is
  refused before it reaches the bus (`error: 3000 is outside the range 0..1500 of
  'setpoint'`). They don't limit Modbus/TCP masters, and a v2.8 node (a fleet edit from
  one) or a downgrade drops them. `"poll": false` makes a writable point write-only, for a
  command register that can't be read: never polled, a write not read back. An integer
  type rounds a fraction (ties to even: `12.5` → 12) and the answer is still `ok`; the log
  line of the write names the raw value written (`raw value 12`). **Pulses:** a
  writable coil with `"pulse_ms": 500` (50–600000) is switched off again that long after
  MQTT switched it on, with a request of its own that takes its turn on the bus (polls
  and masters go on meanwhile); a mapping that stops during a pulse writes false at once,
  before it closes the port, and if false can't be written the log says the coil may
  still be ON. **Fail-safe outputs:** a writable point with `"safe_value"` and
  `"safe_after_s"` (1–86400) is written to that value once the broker connection (for a
  Sparkplug B node with a primary host: that host's STATE) has been away for that many
  seconds, also when it never comes after the mapping's start (an outage counts from its
  first loss and ends once the connection has stayed up for 10 s, or the longest
  `safe_after_s` of its points when that is less, so a broker that keeps dropping the client is away
  all along): once per outage, through
  the write queue and within the point's limits, tried again every 10 s if the unit does
  not answer, logged, shown on the dashboard and in the status (`safe`), and reported by
  the notification *Safe values written* when that is ticked; never by a read-only
  mapping. Without them ser2netweb writes no safe value by itself, and it can't write one
  when it is stopped or without power itself. For that, use a
  heartbeat: the host writes a counter to a holding register through `/set` (or a DCMD)
  every few seconds, and the PLC's own logic (a watchdog timer) puts its outputs in a safe
  state when the counter stops changing. A device's own communication-loss timeout alone
  won't do, as ser2netweb's polling keeps talking to it. Details of both:
  [docs/MODBUS-MQTT.md](MODBUS-MQTT.md). Stopping the mapping (also a save, a restart or an
  import that changes it) answers every write before the MQTT connection closes: the one
  on the bus may finish (at most 2 s; else `error: cancelled: mapping stopped (sent,
  outcome unknown)` or `(not sent)`), the ones still waiting get `error: cancelled: mapping
  stopped`, and a command that comes meanwhile gets `error: mapping stopped`; the log
  says which were not made.
- **Modbus points (edge mode):** each point is `{"name", "unit", "fn", "address", "dtype",
  "scale", …}` in the points JSON of the mapping form, or with **Edit the points as
  fields** one box of fields per point (the JSON stays what the form saves; keys without a
  field, such as `"min"`, are kept). Types: `uint16`/`int16` (one register),
  `uint32`/`int32`/`float32` (two), `int64`/`uint64`/`float64` (four, written with FC16),
  `"string"` with its `"length"` in registers (two characters each; it ends at a NUL,
  trailing spaces are dropped), and `"bool"`: a coil or discrete input, or with `"bit":
  0–15` one bit of a holding or input register; strings and register bits are read-only.
  `"word_order"` says how the device lays out a value's bytes, for reads and writes:
  `"ABCD"` (the default, high register first), `"CDAB"` (low register first, the common
  "word swap" of 32-bit meters), `"BADC"` (each register's bytes swapped) or `"DCBA"`; a
  string's characters come high byte first (`"ABCD"`) or low byte first (`"BADC"`).
  Sparkplug B sends them as Int64, UInt64, Double, String and Boolean (the other types keep
  their datatypes). Values are checked when a mapping is edited (form, REST API, import,
  fleet edit): `"unit": "1"` and `"scale": "0.1"` count as numbers, `"writable": "false"`
  as false, and what can't be used (a scale that is not a number, a misspelt key such as
  `"adress"` in the form) is refused with a message naming the point; the form says where
  invalid JSON breaks (line and column) and keeps what was typed. The keys added in 2.9
  (`word_order`, `bit`, `length`, `min`, `max`, `allowed`, `poll`) are taken only with the
  right type; a stored value the gateway can't use (a hand edit) is ignored, the default
  used, with a warning in the mapping's log at start. **Read neighbouring
  points with one request** (off by default) reads a unit's points of one function that
  lie close together with one request (at most 125 registers or 2000 coils, with up to the
  given number of unused registers in between): 100 points at 9600 baud then take a
  fraction of a second instead of several seconds per poll. A block the slave refuses
  (exception 02 or 03) is read point by point from then on (logged once), and a block
  without a reply counts as no reply for each of its points. **Read these points now** in
  the edit form reads the points as typed (not saved) through the running gateway and
  shows their values; the status (REST API) lists each point's last value, when it was
  read and why the last read failed. **Unit map** (Modbus gateways, optional): `255=1,
  0=1` sends a master's requests for unit 255 and unit 0 to RTU unit 1 and answers them
  with the id the master sent (many masters address a gateway's device as 255 or 0).
  Retries are not added: a unit that stops answering is polled once per cycle (see
  above). A v2.8 node (a fleet edit from one) or a downgrade drops `word_order`, `bit`,
  `length`, `"poll": false` (a write-only point is polled there again), the block reads and
  the unit map, and its polling fails on the new types. Every topic, payload, write and
  Sparkplug B metric in tables, with a REST API example:
  [`docs/MODBUS-MQTT.md`](MODBUS-MQTT.md).
- **MQTT publishing (optional):** publish each mapping's serial lines to an MQTT
  broker (host/port/topic/QoS/TLS/credentials) with a retained birth/death status:
  `<topic>/status` reads `online` after every connect to the broker (a reconnect too),
  and `offline` when the mapping stops or, as the Last-Will, when the broker loses the
  connection. With a blank client ID the broker can't tie a new connection to the one
  that broke, whose Will it may publish only after the new `online` (it waits up to 1.5 ×
  the 30 s keepalive), so `online` is sent once more 50 s after each connect. The
  connection is logged as it changes (connecting, connected, refused with the broker's
  reason, can't connect with the error — DNS, no answer, a TLS certificate — and lost; each
  problem once until it changes), as is a subscription the broker refuses and the first
  failed publish to a topic. The mapping's status (`mqtt` in the REST API: state, broker,
  since, error, dropped messages) and `/metrics` carry it, and the dashboard shows
  **⚠ MQTT: no connection to …** with the reason. A base topic with `+` or `#` (no message
  can be published to it) keeps MQTT off for the mapping, with a log line. Edits (the
  mapping form, the REST API, an import, a cluster node's save) refuse such a base topic,
  a plain-format point name with `+`, `#` or the null character (`/` is fine), and a
  point whose topic the mapping already uses: `status`, `unit<N>/status` with the unit
  states on, or another point's `<point>/set` or `/set/result`. Two enabled mappings on
  the same broker (host:port) can't share an explicit client ID (the broker keeps one
  connection per ID), a Sparkplug B group and edge node ID, or a command topic — a `/set`
  (or a serial mapping's `<topic>/tx`) both would take, or one that the other publishes
  its data to. Mappings that only
  publish to the same topics (a shared base topic, whose `<topic>/status` then shows
  whichever connected last) are allowed, with a warning in the mapping's log when it
  starts. A config.json that already has such a clash keeps loading and running: start-up
  and each start of the mapping log it, and an edit of either mapping has to resolve it
  (or disable one of them); starting a disabled mapping that would clash with an enabled
  one (Start, a bulk start, the REST API, a cluster node) is refused with the reason, as for
  a shared serial port. Two ser2netweb installations can't see each other's mappings:
  give each its own topics and client IDs. Over **TLS**
  the broker's certificate must chain to a CA the system trusts — or, with a **CA
  certificate file** (PEM, or DER), to one in that file only — and name the broker host
  (a DNS name or an IP address); **Check the broker's host name** off accepts a
  certificate that doesn't (it must still come from a trusted CA). Every certificate in
  the CA file is trusted as it is: an intermediate CA, or a self-signed broker's own
  certificate, is enough. A **client
  certificate** (PEM; its key in its own file or in the same one, an encrypted key with
  its **password**) is presented to a broker that asks for one (mutual TLS, such as AWS
  IoT Core); the form never shows a stored key password (a blank field keeps it, *Remove
  the stored password* clears it). The mapping form and the REST API refuse files that
  can't be used; an
  import takes such a mapping with a warning, and a mapping whose files are gone keeps
  loading and runs without MQTT (logged, shown on the dashboard) — never in clear text.
  A relative path names a file in the data folder, as for a mapping's TLS files.
  In Docker put the files under `/data` (for example `/data/certs/`); the Windows service
  must be able to read them. While the
  broker is away, QoS 0 messages are lost (counted as dropped); at QoS 1/2 up to 10 000
  messages per mapping wait and go out after the reconnect — beyond that the newest are
  dropped (counted, logged once per outage) — and polled Modbus values keep only the
  latest value of each point instead (no burst of stale readings after an outage).
  Stopping or restarting a mapping waits at most 3 s for the broker to take its last
  message (`offline`, or a Sparkplug NDEATH; beyond that the Last-Will says the same),
  without holding up the other mappings or the UI. **MQTT version** (`mqtt.protocol`) is
  3.1.1 by default; with **5** the connection speaks MQTT 5 (paho-mqtt 1.6 and 2.x):
  **Clean start** (on by default; off, with a client ID and a **session expiry**, the
  broker keeps the subscriptions and delivers the QoS 1 commands that came while the
  connection was away — so leave it on unless you want exactly that), a **message expiry
  of retained data** (off by default: the broker stops handing out a retained line or
  value that long after it was published), and the broker's reason codes in the log and
  the status (`reason_code`: why it refused or ended the connection; `rejected`:
  publications it refused, with paho-mqtt 2.x). Sparkplug B on MQTT 5 always connects with
  clean start and no session, as its specification asks. **Retain the data** (plain format)
  publishes the serial lines and the polled Modbus values retained, so a subscriber that
  connects later (Home Assistant, Node-RED, Telegraf) gets the last one at once instead of
  waiting for the next poll or line (Sparkplug B never retains data, command results are
  not retained; to drop a retained value, publish an empty retained message to its
  topic). Modbus values are plain text by default; **Value format: JSON** publishes
  `{"value": 21.5, "ts": 1731400000123, "quality": "good"}` (`ts`: when it was read, in ms
  since the epoch; a bit is `true` / `false`, a NaN reading `null`), and once
  `{"value": null, …, "quality": "bad"}` for a point whose read fails or whose unit stops
  answering, until it reads again. The client speaks MQTT 3.1.1.
  Needs `paho-mqtt` (optional; the bridge runs normally without it). A line ends at **LF**
  (the default; a CR before it is left out), **CR** (scales, analyzers and other devices
  that end their records with CR; an LF next to it is left out) or **CR or LF**
  (`mqtt.line_end`); past 64 KiB without a line end the oldest bytes are dropped, and the
  log says so once. **Write messages on `<topic>/tx` to the device** (`mqtt.tx_enabled`,
  off by default) writes each message to the serial port as it is, in one piece between
  what TCP clients send, and answers on `<topic>/tx/result` (`ok` / `error: …`: read-only,
  too long, busy with 64 KiB waiting, port not open); a retained one is never written. A
  **poll string** (`options.poll_string`, with `\r \n \t \\ \xHH`) is sent every **poll
  interval** while the port is open and no TCP client is connected (or always, with **Also
  while a TCP client is connected**), so a device that only answers queries reaches MQTT, a
  trace or a UDP target without an external poller holding the TCP connection.

### Web UI

- **Dozens of mappings:** add/edit/delete/start/stop from one screen, with live status;
  search, state filter, sorting and start/stop/restart of the selected mappings (*Select
  all shown*; a bulk action acts on the ticked rows the filter shows and asks first). The
  search ignores letter case and accents, Turkish İ/ı included (`istanbul` finds
  *İSTANBUL DEPO*, `corlu` *Çorlu*), and names sort with numbers as numbers (*Hat 2*
  before *Hat 10*; detected ports COM2 before COM10). The
  table is redrawn only when what it shows changed: new byte counts update just their
  cells, connection times count on in the browser, and a background tab doesn't refresh
  it — so no flicker, and a selection, a tooltip or a click stays. The rendering runs
  outside the event loop that drives the bridges. In / Out are shown in B / KB / MB / GB
  (exact counts in the REST API and `/metrics`).
- **Change history:** the configuration's versions with when, who and what changed, the
  differences between any two (or with what runs now) per mapping, CAN bus and settings
  section with the secrets masked, and one mapping or CAN bus restored from a version as a
  live change ([Change history](#change-history)).
- **Turkish / English UI:** pick **TR / EN** in the top bar (remembered per browser);
  otherwise the browser's language or the admin's default (Settings → Web UI access), which
  notifications use as well. Logs, the audit log and the REST API stay English.

### Monitoring and traces

- **Prometheus, Grafana & centralized Syslog (RFC 5424):** ready-to-import Grafana dashboard
  (`packaging/monitoring/grafana-dashboard.json`), Prometheus alert rules & scrape config,
  and built-in RFC 5424 Syslog forwarding (UDP / TCP / TLS 1.2+) for audit records, alerts,
  and service logs under **Settings → Syslog (RFC 5424)** — see
  [Monitoring & Syslog](MONITORING.md).
- **Observability:** per-mapping traffic trace (hex/timestamp, rotated files, downloadable
  from the UI), Prometheus `/metrics`, an audit log page, live log viewer, an in-browser
  **serial console** (xterm.js over WebSocket — watch traffic or type to the device) and a
  timestamped **live hex view** of both directions. The dashboard's **In / Out** counters
  (also `bytes_in` / `bytes_out` in `/api/v1/status`, `ser2net_mapping_bytes_in_total` /
  `ser2net_mapping_bytes_out_total` in `/metrics`) are the bytes read from and written to
  the serial device, counted once however many clients share it (serial↔serial: A → B /
  B → A). Data from the network that could not be written to the device (its port was not
  open, or a UDP datagram found the queue full) is counted as dropped (`bytes_dropped`,
  `ser2net_mapping_bytes_dropped_total`), flagged on the dashboard and logged.
- **Traffic history** (3.6.0): every mapping and CAN bus keeps who connected, when and from
  where, what went to the device and came back, and what happened on the line, in a
  circular store of a size per line with a hash chain; a History tab with filters, follow
  mode and Modbus decoding, downloads as text, CSV, JSON Lines, pcapng, CAN log formats or
  a raw archive ([Traffic history](#traffic-history)); the history sent to a folder, SFTP,
  FTPS, SMB, WebDAV or S3-compatible storage file after file, and encrypted configuration
  backups ([Archive destinations](#archive-destinations)).
- **Console commands and sequences** (3.6.0): saved commands (shared, per mapping, per
  account), step-by-step sequences with waits, checks, pacing, an echo check and
  parameters, run on the server on one mapping or many at once with their own values (a
  table or CSV), alone on the port while they run, with transcripts; XMODEM / YMODEM file
  sending; all of it in the REST API too ([more](#console-commands-and-sequences)).

### Notifications

- **Notifications:** a webhook (JSON, Slack, Microsoft Teams, Discord, Telegram) and/or
  e-mail (SMTP). On by default: a device is lost or comes back, a mapping fails to start, a
  connect-out mapping loses or regains its remote server. Ticked in Settings when wanted:
  clients come and go, a sign-in fails, the data disk is almost full (below the free space
  at which traces pause; all.log warns in any case), **no data from a device** (a mapping's *No-data alarm* in its
  options: the port is open but the device has sent nothing for that many seconds, or, for
  a device that speaks only when asked, what was sent to it got no answer; also shown on
  the dashboard, in the mapping's log and in `/metrics`, with the time of the device's last
  byte, `ser2net_mapping_last_rx_timestamp_seconds`) and data from it again, a **cluster
  node offline** (a node heard from that is no longer heard from for 20 s, or a configured
  peer that misses two answers a minute apart) and back, and **ser2netweb started** (15 s
  after a start: which mappings run, and whether the previous run was ended by the event
  loop watchdog), and a **Modbus unit** that a gateway polls **stops answering** (no reply
  to any of its points in 3 polls in a row) or answers again, a **TLS certificate about
  to expire** (the admin UI's and each enabled TLS mapping's, read once a day: one message
  when fewer than 30, 7 and 1 days are left and one once it has ended — once per
  certificate, threshold and channel, also across restarts: a channel the message did not
  reach (the mail server down, say) gets it at the next daily check, and only that one;
  a certificate whose mapping is disabled or the admin UI's TLS off for a while is not
  told again; a renewed certificate starts afresh),
  the **system clock stepped** while ser2netweb runs (see *Time synchronisation*),
  **safe values written** (a gateway wrote points to their `safe_value`: the broker or the
  Sparkplug primary host was away for their `safe_after_s`), a **new ser2netweb release**
  (once per release), **ser2netweb updated** (the first start of a newer version), an
  **update failed** (see *Updates*), **traffic content matched** (a mapping's content
  rules: a text, regular expression or hex bytes in what the device sends or is sent, with
  a short excerpt) and a **content rule switched off** (its regular expression took too
  long; see [Content alerts](#content-alerts)).
  Repeats are suppressed, and a test message can be sent. The same events are logged in all.log whether or not they are
  sent.
  With a public URL (Settings → Reverse proxy) each message ends with it, and the JSON
  format has a `url` field. The client events send the client's IP address, a failed
  sign-in the account name (or `(unknown user)`) and the IP address; *Leave out personal
  data* sends addresses only as their network (`10.0.5.x`, IPv6 /48), no account names and no
  traffic excerpts,
  and e-mail can go to each recipient separately. Messages are in the default language set
  under *Web UI access* (English while that is the browser's language). SMTP user names and passwords and webhook URLs may contain Turkish
  (any non-ASCII) letters: the credentials are sent UTF-8 encoded (SMTP AUTH PLAIN / LOGIN /
  CRAM-MD5), the URL IDNA- and percent-encoded.

### Security and accounts

- **Security:** password (set on first access, scrypt), optional two-factor sign-in
  (TOTP codes from an authenticator app) per local account, CSRF, signed-cookie sessions,
  login rate-limiting, strict security headers; sessions end at logout, on a password
  change, per user or for everyone (Settings), and a lost password is reset with
  `ser2netweb --set-password` (see Security).
  For trusted networks the login requirement can be switched off under **Settings → Web
  UI access** (visitors then use the UI with a chosen role; see Security).
- **Multi-user / RBAC:** `admin` / `operator` / `viewer` roles — viewer is read-only and
  watches what the devices send; operator manages mappings and also sees what is sent to
  the devices (hex view, trace files: where a password typed at a device prompt ends up);
  admin does everything plus user management. Existing single-password setups migrate
  automatically to one `admin` user.
- **LDAP / Active Directory auth (optional):** users authenticate by binding to the
  directory; LDAP group membership maps to a role. Works alongside local accounts;
  needs `ldap3`. LDAPS / StartTLS check the server's certificate (the system's CAs or
  your own CA file). Setup for Active Directory and OpenLDAP: [`docs/SSO.md`](SSO.md).
- **OIDC single sign-on (optional):** authorization-code flow with PKCE, with Keycloak /
  Entra ID / Google / Okta; the id_token is validated (signature/iss/aud/exp/nonce) and a
  claim maps to a role. Needs `authlib`. Keycloak, Entra ID and Google settings, and what
  to look for in `all.log`: [`docs/SSO.md`](SSO.md).

### REST API and LAN cluster

- **REST API:** a JSON API (`/api/v1`) for automation — mapping CRUD, start/stop/restart,
  status and ports; **bearer-token** auth (with a role — `viewer` is read-only); OpenAPI
  3.0 (`/api/v1/openapi.json`). The token is generated in Settings. A change is live until it
  is saved as default (`/live-changes`, `.../save-default`, `.../revert`).
- **LAN cluster (fleet management):** nodes on the same network **auto-discover** each
  other (signed UDP broadcast — no mDNS) and one node shows **every node's mappings in a
  single table**, each row tagged with its host (name + IP) and each node's **health**
  (uptime · version · running/total). Operators can **remotely start/stop/restart and edit**
  a peer's mappings from that view. For routed/L3 networks broadcast can't reach, add
  **manual peers** (host:port). Trust = the **same shared key** on every node (any
  characters, Turkish letters too; it is Unicode-normalised (NFKC) before use, so the same
  key typed or pasted elsewhere matches); off by default, enable under Settings → LAN cluster.
  Requests between nodes are **signed** with the key instead of carrying it (only nodes
  running 2.8.0 or older still get the key itself; see Security → LAN cluster). Peers are
  always contacted directly, never through an HTTP proxy (`HTTP(S)_PROXY` / `ALL_PROXY`
  apply to webhooks and SSO only). A peer's live changes (3.4.0 and later) show as badges
  and greyed rows of what it deleted live, with **Save as default** and **Back to default**.

### CAN

- **CAN buses:** USB-CAN adapters (SocketCAN on Linux, Kvaser CANlib on Windows) shared over
  the network: a live trace, the identifiers, sending under a transmit policy and locks, a
  diagnosis, bit timing, driver tests, DBC signals, a rest-bus simulation, alerts, MQTT,
  recordings (captures on triggers, a flight recorder, a continuous trace), replay of log
  files and a serial + CAN timeline; the
  `ser2netweb-can` client (MIT) with a python-can interface and vcan / Kvaser bridges;
  socketcand, SLCAN, cannelloni and pcapng services; lending the adapter over USB/IP. See
  *CAN buses* below and [`docs/CAN.md`](CAN.md).

### Packaging and platforms

- **Deployment:** official **Docker** image + `docker-compose`; **systemd** unit;
  Linux+Windows × Python 3.10–3.15 **CI** (GitHub Actions).
- **Fully offline:** the required dependencies are bundled as wheels, so no internet is
  needed (the optional ones: see *Offline install*; the standalone binary has them all).

---

## Requirements

- **Python 3.10+** installed, with pip (Debian / Ubuntu / Raspberry Pi OS ship it apart:
  `sudo apt install python3-pip`). Nothing else — dependencies ship in `vendor/wheels/` and
  install to `./lib` on first run (offline), on any OS and CPU. An older `python3` (RHEL /
  AlmaLinux / Rocky 8 and 9) is refused with a message: install a newer one
  (`sudo dnf install python3.11`; `./start.sh` picks it up) or use the standalone binary.
  CI tests 3.10–3.15; a Python past its end of life (3.10) stays supported until a
  dependency pinned for it has a known vulnerability no release for it fixes, announced
  one minor release ahead ([CONTRIBUTING → Python versions](../CONTRIBUTING.md#python-versions)).
- Linux: membership in the serial devices' group to **open** serial ports (listing ports
  needs no privilege). It is `dialout` on Debian, Ubuntu, Raspberry Pi OS, Fedora, RHEL and
  openSUSE, but `uucp` on Arch, Manjaro and EndeavourOS (which have no `dialout` group); a
  device says which: `stat -L -c %G /dev/ttyUSB0`.
  ```bash
  sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"   # then log out/in
  ```
  A port that won't open, a device that disappears, a Raspberry Pi UART:
  [`docs/LINUX-SERIAL.md`](LINUX-SERIAL.md).
- Windows: no extra privileges for COM ports.
- Optional: `cryptography` (`requirements/optional.txt`) to generate a self-signed admin
  certificate, else the `openssl` command is used if there is one.

---

## Install & run

| Way | Runs on | Needs |
|---|---|---|
| [Standalone binary](#standalone-binary-nothing-else-to-install) | Windows x64; Linux x86_64 and arm64 with glibc ≥ 2.28 (Raspberry Pi 3/4/5 with a 64-bit OS) | nothing |
| [winget](#windows-package-managers-winget-scoop-chocolatey) (`winget install haliskilic.ser2netweb`) | Windows 10/11, Windows Server 2016 or newer (x64) | winget; data in `%LOCALAPPDATA%\ser2netweb` |
| [Scoop](#windows-package-managers-winget-scoop-chocolatey) (bucket `haliskilic/scoop-bucket`) | Windows 10/11, Windows Server 2016 or newer (x64) | Scoop; data in `~\scoop\persist\ser2netweb\data` |
| [Chocolatey](#windows-package-managers-winget-scoop-chocolatey) (`choco install ser2netweb`) | Windows 10/11, Windows Server 2016 or newer (x64) | Chocolatey; data in `%LOCALAPPDATA%\ser2netweb` |
| [`.deb` / `.rpm` package](#linux-packages-deb--rpm) (apt / dnf) | Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS; Fedora, RHEL / AlmaLinux / Rocky 8+ (x86_64, arm64) | nothing; data in `/var/lib/ser2netweb` |
| [APT repository](#package-repositories-apt-dnf-zypper) | Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS (amd64, arm64) | nothing; updates come with `apt upgrade` |
| [DNF / YUM repository](#package-repositories-apt-dnf-zypper) (zypper too) | Fedora, RHEL / AlmaLinux / Rocky 8+, openSUSE Leap 15.6+ (x86_64, aarch64) | nothing; updates come with `dnf upgrade` / `zypper update` |
| [Docker](#docker) (GHCR, Docker Hub) | Linux hosts: amd64, arm64, arm/v7 (32-bit Raspberry Pi OS) | Docker |
| [pipx / pip](#pipx--pip) (PyPI) | any OS and CPU | Python 3.10+, pipx; data in the user's data folder |
| [Homebrew](#homebrew-macos-linux) (`brew install haliskilic/tap/ser2netweb`) | macOS (Apple silicon, Intel), Linux | Homebrew; data in `$(brew --prefix)/var/ser2netweb` |
| [AUR](#arch-linux-aur) (`ser2netweb-bin`) | Arch Linux, Manjaro, EndeavourOS (x86_64, aarch64) | an AUR helper or `makepkg`; data in `/var/lib/ser2netweb` |
| [Snap](#snap) (`snap install ser2netweb`) | Linux with snapd (amd64, arm64): USB serial adapters only | snapd; data in `/var/snap/ser2netweb/common/data` |
| From source (below) | any OS and CPU: also macOS, 32-bit ARM, Windows on ARM | Python 3.10+ with pip; offline from the bundled wheels |

```bash
# Linux / macOS / Raspberry Pi (any CPU)
python3 ser2netweb.py            # or: ./start.sh

# Windows
start.bat
```

### Standalone binary (nothing else to install)
Every release attaches a Windows `.exe` and a Linux binary to **GitHub Releases**. Each
is one file with everything inside — Python, OpenSSL, the VC++ runtime (Windows), MQTT /
LDAP / OIDC support — so no Python, `openssl` or other package is needed. Download and
run; config/logs are written to `data/` next to the binary.

| File | Runs on |
|---|---|
| `ser2netweb-windows-x64.exe` | Windows 10/11, Windows Server 2016 or newer (x64) |
| `ser2netweb-linux-x64` | x86_64 Linux with glibc ≥ 2.28: RHEL / AlmaLinux / Rocky 8+, Debian 11+, Ubuntu 20.04+, Fedora, openSUSE Leap 15 (not musl/Alpine — use Docker there) |
| `ser2netweb-linux-arm64` | 64-bit ARM Linux with glibc ≥ 2.28: Raspberry Pi 3/4/5 (64-bit Raspberry Pi OS 11+ or Ubuntu), ARM industrial gateways, AWS Graviton, the same distributions |

Up to 2.9.x these files were called `ser2net-*` (`ser2net-linux-x64`, …); from 3.0.0 on a
release has them under the `ser2netweb-*` names only, so a download script that names the
old ones needs the new names.

Other platforms — 32-bit ARM (32-bit Raspberry Pi OS, armv7 gateways), macOS, Windows on ARM:
run from source (`python3 ser2netweb.py`), which works offline there too (see *Offline install*),
or on 32-bit ARM the Docker image (arm/v7).
Windows 11 on ARM also runs the x64 exe (emulated).

Every release also publishes `SHA256SUMS`, a CycloneDX SBOM per binary (`*.cdx.json`), the
license texts, `ser2netweb-standalone.service`, the systemd unit for the Linux binaries,
`ser2netweb-install.sh`, which installs a binary with it (see *Run as a service*), the
Linux binaries as `.deb` / `.rpm` packages (see *Linux packages*), the PyPI package's wheel
and sdist, and `update-manifest.json`, which the update check reads (see *Updates*); the
binaries, the packages and the manifest carry GitHub build provenance:
`sha256sum -c SHA256SUMS --ignore-missing`,
`gh attestation verify ser2netweb-linux-x64 -R haliskilic/ser2netweb`. The Windows exe is **not
code-signed yet** (it will be once a signing service is configured —
[`docs/maintainers/SIGNING.md`](maintainers/SIGNING.md)), so SmartScreen may warn on first run; verify it on
Windows with `Get-FileHash` against `SHA256SUMS` and `gh attestation verify`, then *More
info → Run anyway* ([`docs/WINDOWS.md`](WINDOWS.md)).

Every pull request and release proves it (`tests/packaging/test_standalone.py`): the bundle may
need nothing but OS-base libraries (glibc ≤ 2.28 / Windows system DLLs; Linux on x86_64
and arm64), the binary must
work with an empty `PATH` (no Python, no `openssl`), and the Linux one must run in clean
AlmaLinux 8/9, Debian 11/12, Ubuntu 20.04/22.04/24.04/26.04, openSUSE Leap 15.6 and Fedora
containers, including a serial port at a rate without a termios constant (250000 baud).

Linux notes: `chmod +x ser2netweb-linux-x64`; serial ports need the devices' group
(`dialout`; `uucp` on Arch, see Requirements). The binary unpacks itself to `$TMPDIR`
(default `/tmp`) on start — if `/tmp` is mounted `noexec`, point `TMPDIR` at a directory
that isn't (`ser2netweb-install.sh` does that for the service). While it runs it keeps that
copy locked and its access times fresh, so tmp cleaners (systemd-tmpfiles, tmpreaper)
don't delete it under a long-running instance; a copy left behind by a killed process
still ages out as usual. For certificate checks (MQTT over TLS, OIDC, LDAPS / StartTLS,
HTTPS webhooks, SMTP over TLS) it uses the distribution's CA bundle, or `SSL_CERT_FILE` /
`SSL_CERT_DIR` if set (unless a CA file is set for the MQTT mapping or for LDAP).

`ser2netweb --about` shows the versions (Python, OpenSSL, components) and where each
component is loaded from, with the known folders shortened (`<python>`, `<ser2netweb>`,
`<bundle>`, `<override>`, `~`) so the account name in a path stays out — add it to bug
reports, and mask IP addresses, user names and the host name in log lines you paste.
`ser2netweb --licenses` prints the license text of every component inside the
executable (releases also attach it as `*.THIRD-PARTY-LICENSES.txt`).

Build it yourself — Windows: `pwsh tools\build_standalone_windows.ps1` (what the release
runs: the pinned python-build-standalone interpreter, the hash-locked packages, license
texts and SBOM), or with a Python 3.12 of your own
`pip install --require-hashes --only-binary=:all: -r requirements/lock.txt -r requirements/build.txt && pyinstaller packaging/pyinstaller/ser2netweb.spec`
(the spec then writes the `--licenses` text itself, from that environment);
Linux (in an old-glibc container, so the result runs on older distributions too):
`docker run --rm -v "$PWD:/src" -w /src almalinux:8 bash tools/build/build_standalone_linux.sh`.

On first run:
1. The **console** asks which local IP the admin UI binds to (machine IPs, every
   interface for IPv4, IPv6 or both, or custom) and a port (default 8080).
   Headless/service default is the safe **127.0.0.1**.
2. Open the printed URL; **set the admin password** on the first screen. Open it by the
   machine's IP address or `localhost`: reached through another host name (a reverse
   proxy, the Docker host's name) the setup page also asks for the one-time code in
   `data/setup-code.txt`, so that no other web page can claim a new install (DNS
   rebinding). No browser at hand: `ser2netweb --set-password admin` (see Security).
3. From the dashboard, **+ Add mapping**: pick a COM/tty and map it to an IP:port.

Change the bind IP later:
```bash
python3 ser2netweb.py --reconfigure
```

### Windows package managers (winget, Scoop, Chocolatey)
The same `ser2netweb-windows-x64.exe` of each release (checked against its SHA-256), put on
`PATH` as `ser2netweb` and kept up to date by the package manager:
```powershell
winget install haliskilic.ser2netweb        # later: winget upgrade haliskilic.ser2netweb
scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket
scoop install haliskilic/ser2netweb         # later: scoop update ser2netweb
choco install ser2netweb                    # (elevated) later: choco upgrade ser2netweb
```
The package manager owns the program's folder, so ser2netweb keeps its data out of it
(`ser2netweb --about` names the package manager, `ser2netweb --help` the data folder;
`--data-dir` chooses another):

| | Data (`config.json`, backups, logs) |
|---|---|
| winget | `%LOCALAPPDATA%\ser2netweb` (3.0.0: `data\` in winget's package folder, which upgrades keep and later versions go on using) |
| Scoop | `~\scoop\persist\ser2netweb\data`, the folder Scoop keeps across updates (`scoop uninstall --purge ser2netweb` deletes it) |
| Chocolatey | `%LOCALAPPDATA%\ser2netweb` (from the first release that recognises Chocolatey's folder; 3.0.0 isn't pushed there) |

As a service: `ser2netweb --install-service` from an elevated prompt copies the exe to
`C:\Program Files\ser2netweb\` (data in `C:\ProgramData\ser2netweb\`), as with the
downloaded exe, so the package manager's upgrades don't reach the service: after one, run
`ser2netweb --install-service` again; before removing the package,
`ser2netweb --uninstall-service` ([`docs/WINDOWS.md`](WINDOWS.md#winget-scoop-and-chocolatey)).

### Linux packages (.deb / .rpm)
Every release also has the Linux binary as a package, for x86_64 and arm64:
`ser2netweb_X.Y.Z_amd64.deb` / `ser2netweb_X.Y.Z_arm64.deb` (Debian 11+, Ubuntu 20.04+, 64-bit
Raspberry Pi OS) and `ser2netweb-X.Y.Z-1.x86_64.rpm` / `ser2netweb-X.Y.Z-1.aarch64.rpm`
(Fedora, RHEL / AlmaLinux / Rocky 8+), X.Y.Z being the release's version. Download it (and
`SHA256SUMS` to check it), then:
```bash
sudo apt install ./ser2netweb_X.Y.Z_amd64.deb      # Debian, Ubuntu, Raspberry Pi OS
sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm   # Fedora, RHEL, AlmaLinux, Rocky
sudo systemctl enable --now ser2netweb             # installing it doesn't start it
```
It installs the binary as `/usr/bin/ser2netweb`, its unit as
`/usr/lib/systemd/system/ser2netweb.service` (`ser2netweb-standalone.service` with that path:
the same sandbox), the account `ser2netweb` and its data directory `/var/lib/ser2netweb`
(0700), and the licence texts and this guide (`GUIDE.md`, the Turkish `REHBER.md`) in
`/usr/share/doc/ser2netweb`. Installing it neither enables nor starts the service;
`sudo systemctl enable --now ser2netweb` does, and the web UI then
listens on `127.0.0.1:8080` (for the network: `sudo systemctl edit ser2netweb`, see *Run as
a service*). It also installs `ser2netweb-helper.service`, the optional root helper that sets
the bit rate and modes of the CAN interfaces `/etc/ser2netweb/helper.json` names, off as well
(`sudo systemctl enable --now ser2netweb-helper`; examples of that file and of
systemd-networkd's CAN settings in `/usr/share/doc/ser2netweb/examples`).
Without `--data-dir` the packaged `ser2netweb` works on that data directory:
`sudo -u ser2netweb ser2netweb --set-password admin` sets the first password. A newer
package (`apt install` / `dnf install` of its file) restarts a running service; removing it
(`sudo apt remove ser2netweb`, `sudo dnf remove ser2netweb`) stops and disables the service
and keeps `/var/lib/ser2netweb` and the account (delete them by hand). It is unrelated to the
classic ser2net daemon's `ser2net` package: both can be installed.
`gh attestation verify ser2netweb_X.Y.Z_amd64.deb -R haliskilic/ser2netweb` checks where it
was built. The package doesn't move a 2.9.x install (`ser2net.service`, `/var/lib/ser2net`): `ser2netweb-install.sh`
does (*Upgrading from 2.9.x* under *Run as a service*). A binary installed by
`ser2netweb-install.sh` has its unit in `/etc/systemd/system`, which hides the package's:
switch with `sudo sh ser2netweb-install.sh --uninstall` (the data stays), then the package.

### Package repositories (apt, dnf, zypper)
The same packages also come from signed repositories on GitHub Pages,
<https://haliskilic.github.io/ser2netweb/packages/>, so the package manager keeps them updated (the
newest three releases, x86_64 and arm64; [docs/PACKAGES.md](PACKAGES.md) has updating,
removing and how they are checked):
```bash
# Debian, Ubuntu, Raspberry Pi OS (64-bit)
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update
sudo apt install ser2netweb
# Fedora, RHEL, AlmaLinux, Rocky
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb
# openSUSE
sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc
sudo zypper addrepo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo zypper refresh
sudo zypper install ser2netweb
sudo systemctl enable --now ser2netweb             # installing it doesn't start it
```
They are signed with the key `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799` (RSA
4096, until 2031-11-12; `ser2netweb-archive-keyring.asc` / `.gpg` on the site and
[`packaging/linux/ser2netweb-archive-keyring.asc`](../packaging/linux/ser2netweb-archive-keyring.asc)):
dnf shows it on the first install, accept it only with this fingerprint. The `.rpm` files
in the repository are signed with it too, and dnf and zypper check both: the repository
metadata, which holds the SHA-256 of every package, and each package's own signature
(`repo_gpgcheck=1`; `gpgcheck=1` for dnf, `pkg_gpgcheck=1` for zypper, which otherwise
skips a package's signature once the metadata's is good). A `ser2netweb.repo` fetched while
the packages weren't signed yet says `gpgcheck=0` and keeps working (the metadata is still
checked); fetching it again (for zypper: removing the repository and adding it again) turns
the package check on. The release's `.rpm` assets on GitHub are the unsigned build of the
same packages (`SHA256SUMS`, `gh attestation verify`); [docs/PACKAGES.md](PACKAGES.md)
has the details.

### pipx / pip
The PyPI package `ser2netweb`, for any OS and CPU with Python 3.10 or newer:
```bash
pipx install ser2netweb             # or "ser2netweb[all]": also MQTT, LDAP, OIDC, certificates
ser2netweb                          # the first run asks for the web UI's address
pipx upgrade ser2netweb
```
pip installs the dependencies from PyPI (ranges around the pins of `requirements.txt`), so it
needs the network or an index mirror; the wheels in `vendor/wheels` are for the source
checkout. The extras `mqtt` (paho-mqtt), `ldap` (ldap3), `oidc` (authlib), `tls`
(cryptography: self-signed certificates in-process), `can` (python-can: CAN adapters without
a Linux driver), `dbc` (cantools: ARXML, KCD and SYM databases; DBC files need nothing)
and `all` add the optional packages (later: `pipx inject ser2netweb paho-mqtt`). A pip /
pipx install keeps its data in the user's data folder, never next to the package:

| OS | Data folder |
|---|---|
| Linux and other Unix | `$XDG_DATA_HOME/ser2netweb`, else `~/.local/share/ser2netweb` |
| macOS | `~/Library/Application Support/ser2netweb` |
| Windows | `%LOCALAPPDATA%\ser2netweb` |

`--data-dir` (or `--config`) chooses another; `ser2netweb --help` names this one and
`ser2netweb --about` says `Build: Python package (pip / pipx)`. `python -m ser2netweb` runs
the same. For a service take the binary, the packages or Docker: a pip install isn't a
Windows service (`--install-service` refuses), and it has no systemd unit of its own.

### Homebrew (macOS, Linux)
The tap `haliskilic/tap` has a formula that builds ser2netweb from the release's source into
a virtual environment of Homebrew's Python 3.15, with MQTT, LDAP, OIDC, SFTP (`asyncssh`),
SMB (`smbprotocol`) and `cryptography` (from Homebrew's own formula); `bcrypt` (passphrase-protected
OpenSSH keys for SFTP: needs Rust and build-time crates.io access to build from source) and
the CAN extras (`python-can`, `cantools`) are left out (passwords, unencrypted OpenSSH keys
and PEM/PKCS#8 keys work with SFTP):
```bash
brew trust haliskilic/tap                 # once: Homebrew loads another tap's formulae once trusted
brew install haliskilic/tap/ser2netweb
brew services start ser2netweb            # the web UI on 127.0.0.1:8080, also after a restart
ser2netweb --data-dir "$(brew --prefix)/var/ser2netweb" --set-password admin
```
The service runs as you (a launchd agent on macOS, a systemd user unit on Linux) with its
data, `all.log` too, in `$(brew --prefix)/var/ser2netweb`; `brew services info ser2netweb`
shows it. After `brew upgrade ser2netweb`: `brew services restart ser2netweb`;
`brew uninstall ser2netweb` keeps the data folder. `--data-dir` as above works with every
version; after 3.0.0 that folder is also the default of a Homebrew install, and
`ser2netweb --about` says `Build: Homebrew formula`. 3.0.0 without `--data-dir` kept its data
in the user's data folder (as a pip install does): while that folder has a `config.json` and
`$(brew --prefix)/var/ser2netweb` has none, later versions go on using it. Serial ports: `/dev/cu.usbserial-*` /
`/dev/cu.usbmodem*` on macOS; on Linux your account needs the ports' group (`dialout`, `uucp`
on Arch). The tap proposes each new release's formula within a day (its workflow "bump");
`packaging/homebrew/make_formula.py` makes it.

### Arch Linux (AUR)
The AUR package `ser2netweb-bin` is the release's binary for x86_64 and aarch64, installed
as the `.deb` installs it:
```bash
yay -S ser2netweb-bin                     # or paru, or by hand:
# git clone https://aur.archlinux.org/ser2netweb-bin.git && cd ser2netweb-bin && makepkg -si
sudo systemctl enable --now ser2netweb    # installing it doesn't start it
sudo -u ser2netweb ser2netweb --set-password admin
```
It installs `/usr/bin/ser2netweb`, the unit `/usr/lib/systemd/system/ser2netweb.service`
(`ser2netweb-standalone.service` with that path and `SupplementaryGroups=uucp`, Arch's serial
group), the account `ser2netweb` and `/var/lib/ser2netweb` (sysusers.d / tmpfiles.d, as the
`.deb`) and the licence texts in `/usr/share/licenses/ser2netweb-bin`. An upgrade doesn't
restart a running service (`sudo systemctl try-restart ser2netweb`); removing the package
keeps the data and the account. It is unrelated to the classic daemon's `ser2net` package:
both can be installed. Every release updates it (`.github/workflows/aur.yml`, which builds and
installs it in an Arch container first); `packaging/aur/make_pkgbuild.py` makes the
`PKGBUILD`.

### Snap
The snap `ser2netweb` (strict confinement; amd64, arm64) is the release's binary with a
service that is off until you enable it:
```bash
sudo snap install ser2netweb
sudo snap connect ser2netweb:raw-usb            # USB serial adapters (not connected by itself)
sudo snap connect ser2netweb:hardware-observe   # the port list's details (optional)
sudo snap connect ser2netweb:can-bus            # CAN buses: SocketCAN adapters (can0 ...)
sudo snap start --enable ser2netweb.daemon      # the web UI on 127.0.0.1:8080
sudo ser2netweb --data-dir /var/snap/ser2netweb/common/data --set-password admin
sudo snap set ser2netweb bind-ip=0.0.0.0 port=8080   # the web UI on the network (use TLS there)
```
A strictly confined snap opens a serial device only through an interface. `raw-usb`, which
snapd itself provides on every Ubuntu and which you connect by hand, allows `/dev/ttyUSB*`
and `/dev/ttyACM*`: USB serial adapters, also by their `/dev/serial/by-id` names.
`serial-port` needs a slot that a gadget snap (Ubuntu Core) or snapd's experimental hotplug
provides. Built-in UARTs (`/dev/ttyS*`, a Raspberry Pi's `/dev/ttyAMA0` / `serial0`) can't
be reached from the snap on a regular Ubuntu: use the `.deb`, the binary or Docker for them.
A CAN bus on a SocketCAN adapter (`can0` ...) needs the `can-bus` interface, which is not
connected by itself either (`sudo snap connect ser2netweb:can-bus`). The snap can't change an
interface's bit rate (the root helper, `ser2netweb-helper.service`, isn't part of it): set it
on the host, with systemd-networkd (`packaging/can/80-can.network`) or `ip link`.
The service runs as root inside the confinement (as snap services do), with its data in
`/var/snap/ser2netweb/common/data`, which `sudo snap remove --purge ser2netweb` deletes;
`sudo snap logs ser2netweb.daemon` shows its log. `snap set ser2netweb port=8090` alone is
that port on `127.0.0.1`; `snap unset ser2netweb bind-ip port` goes back to `config.json`'s
address. A snap with classic confinement (no sandbox) would need a
Snap Store review the maintainer asks for; there is none.

### Command-line options
`python3 ser2netweb.py [options]`, `ser2netweb-linux-x64 [options]`, `ser2netweb-windows-x64.exe
[options]` (`--help` lists them, and the commands `history verify`, `history export` and
`backup decrypt`, each with its own `--help`). `ser2net.py`, the start script's name up to 2.9.x, still
works and runs the same, so units and scripts that name it need no change:

| Option | What it does |
|---|---|
| `--data-dir DIR` | where `config.json`, its backups, the logs and traces live (default: `data/` next to `ser2netweb.py` or the binary, for Scoop's in its persist folder; `/var/lib/ser2netweb` for the `.deb` / `.rpm` / AUR package's; the data directory of its service for a distribution's package built from the recipes in `packaging/` (`/var/lib/ser2netweb`; FreeBSD `/var/db/ser2netweb`, MacPorts `/opt/local/var/db/ser2netweb`, or the user's data folder while only that has a `config.json`, as an older package left it; `--about` then says `Build: distribution package (<its name>)`, see [docs/maintainers/PACKAGING.md](maintainers/PACKAGING.md)); the user's data folder for a pip / pipx, winget or Chocolatey install, see *pipx / pip* and *Windows package managers*; `$(brew --prefix)/var/ser2netweb` for Homebrew's, or the user's data folder that 3.0.0 used there, see *Homebrew*; `/var/snap/ser2netweb/common/data` for the snap's, as root); give ser2netweb a folder of its own |
| `--config FILE` | a `config.json` elsewhere; its folder is the data directory then |
| `--reconfigure` | ask again for the admin UI's address and port on the console, then start |
| `--online` | let the dependency bootstrap fall back to PyPI for a wheel `vendor/wheels/` lacks (source installs) |
| `--no-bootstrap` | skip the dependency bootstrap (the packages are importable already) |
| `--version` | print the version and exit |
| `--about` | print the versions of Python, OpenSSL and the components, and where each is loaded from |
| `--licenses` | print the licence texts of ser2netweb and every bundled component |
| `--healthcheck` | exit 0 when this data directory's running instance answers on `/healthz`, else 1 |
| `--set-password USER` | set a local account's password (making it an admin account if it doesn't exist), sign its sessions out and turn its two-factor sign-in off; also while ser2netweb runs |
| `--sign-out-all` | end every web UI session (a new session key) |
| `--reload` | have the running ser2netweb of this data directory apply `config.json` again (SIGHUP and `systemctl reload` do the same) |
| `--check-update` | look for a newer release now, with the sources of `config.json` (default GitHub), and say how to update this installation; exit 0 up to date, 2 a newer release, 1 a failed or refused check (see *Updates*) |
| `--make-update-mirror DIR`, `--version X` | fill DIR with the latest release from GitHub (or X), checked against `SHA256SUMS` and GitHub's attestations, for nodes whose update source is that folder (see *Updates*); `--version` alone prints the version |
| `--update`, `--version X`, `--from DIR`, `--yes` | look for a newer release, download and verify this installation's file and install it, where this kind of installation installs an update by itself (the Windows exe and service, the Linux binary, a pip environment; elsewhere it says so); it asks first unless `--yes`; `--version X`: only that release; `--from DIR`: from a folder instead of `config.json`'s sources; exit 0 installed or up to date, 1 not installed (see *Updates*) |
| `--install-service`, `--uninstall-service`, `--service-name NAME`, `--allow-unsafe-location` | the Windows service ([`docs/WINDOWS.md`](WINDOWS.md)) |

`--set-password`, `--sign-out-all`, `--reload`, `--about`, `--licenses`, `--version`,
`--healthcheck`, `--check-update`, `--make-update-mirror` and `--update` do their work and
exit; the others start ser2netweb.

### Environment variables
What a container, a service unit or a script sets for a run (each is explained with its
feature):

| Variable | What it sets |
|---|---|
| `SER2NETWEB_BIND_IP`, `SER2NETWEB_PORT` | the admin UI's address and port, which win over `config.json` at every start (`*`: every interface, IPv4 and IPv6); each works on its own: the port alone keeps `config.json`'s bind IP (3.0.0 ignored a port set without a bind IP) |
| `SER2NETWEB_ADMIN_PASSWORD_FILE`, `SER2NETWEB_ADMIN_USER` | the first admin account, from a file (a Docker secret), while there is no account |
| `SER2NETWEB_NODE_NAME` | this instance's name |
| `SER2NETWEB_PUBLIC_URL`, `SER2NETWEB_TRUSTED_PROXIES` | what Settings → Reverse proxy sets |
| `SER2NETWEB_LOG_STDOUT=off` | the log lines in `all.log` only |
| `SER2NETWEB_LOW_PORTS=1` | Docker: ports below 1024 on the host network |
| `SER2NETWEB_LOOP_WATCHDOG` | the event loop watchdog's limit in seconds (`0`: off) |
| `SER2NETWEB_WINDOWS_LOOP=proactor`, `SER2NETWEB_WINDOWS_SERIAL=pyserial` | Windows: the event loop, the serial port class |
| `SER2NETWEB_LIB_OVERRIDE` | a folder whose Python modules load before the bundled ones (ldap3, LGPL) |
| `SER2NETWEB_SOURCE_URL` | the footer's source code link, for a modified copy |
| `SER2NETWEB_ARCHIVE_FOLDERS` | the folders a folder archive destination may use (`:`-separated, on Windows `;`; see *Archive destinations*) |

Up to 2.9.x their names began with `SER2NET_` (`SER2NET_BIND_IP` and so on). The old names
still work, so compose files, units and scripts that use them need no change; when both
names of a variable are set, the `SER2NETWEB_` one wins, also when it is set to an empty
value.

### Offline install (no-internet machine)
Dependencies live in `vendor/wheels/`; `ser2netweb.py` installs them to `./lib` on first
launch (`pip install --no-index`). No internet needed. The set covers Python 3.10–3.15 on
every OS and CPU: everything but psutil is pure Python, and psutil (the network interface
list) is bundled for Linux x86_64 and Windows x64. Elsewhere — ARM Linux (32- and 64-bit
Raspberry Pi OS), macOS, Alpine/musl, Windows on ARM or a 32-bit Windows Python — the first
launch installs the set without it and says so; the interface lists then come from Python's
standard library, which may miss an interface (`--about` shows `psutil not installed`;
`python3 bootstrap.py --online` adds it from PyPI where it has a wheel for the machine or a
C compiler is there). CI runs this offline first start on Linux x86_64 and arm64, Windows,
macOS and 32-bit ARM (armv7, emulated). After a `requirements.txt` change, refresh the set with
`python3 tools/release/refresh_wheels.py` (`tests/packaging/test_vendor_wheels.py` checks it). Each wheel's
sha256 is in `vendor/wheels/SHA256SUMS`, and the first launch refuses to install from a set
where a listed wheel differs (CI compares every wheel with the file PyPI publishes); wheels
you add yourself aren't listed and install as they are.
To enable the optional features (MQTT/LDAP/OIDC) on an offline source install, download
their wheels too: `pip download -r requirements/optional.txt -d vendor/wheels`, then
`pip install --no-index --find-links vendor/wheels -r requirements/optional.txt`. (The
standalone binary already bundles them.)

### Upgrading a source install
Update the files (`git pull`, or unpack the new source over the old one) and restart
ser2netweb. When the new version pins other dependency versions, its first start installs
them into `lib/`, offline and once (a few seconds); packages you added to `lib/` stay, and
the old versions' metadata is removed. `lib/.ser2net-deps.json` records what `lib/` was
installed for (the pins, the Python version, the platform), so a new Python is handled the
same way. Upgrading from 2.8.x or older, this first start replaces what those versions left
in `lib/` (possibly 2.7's starlette and anyio, which have published advisories).
When that can't be done — no pip for that Python, `lib/` not writable for the account
ser2netweb runs as, or another ser2netweb still running from the same folder — ser2netweb starts
with the old `lib/` and
says why in its log (`WARNING: … ./lib …`). It also starts on an out-of-date `lib/` (2.7's
packages included) and only warns; as those old packages have published advisories, run
`python3 bootstrap.py` after the upgrade.
`python3 bootstrap.py` installs the set by hand (stop ser2netweb first, and run it as the
account ser2netweb runs as, e.g. `sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py`); with
`--no-bootstrap` that is the way after every upgrade, and the start-up log warns while
`lib/` is out of date. The one-off commands (`--set-password`, `--sign-out-all`, `--reload`,
`--about`, `--install-service`), which may run beside a running ser2netweb, leave `lib/` as it is and
only warn.

### Docker
```bash
docker compose up -d        # edit `devices:` and `ports:` in docker-compose.yml first
```
Without compose, use the `docker run` command in
[`docs/DOCKER.md`](DOCKER.md#plain-docker-run) (the published image,
`--restart unless-stopped`, `--init`, the mapping ports, a `/dev/serial/by-id` device, log
limits).
Published image (every release; amd64, arm64, and arm/v7 for 32-bit ARM such as 32-bit
Raspberry Pi OS): `docker pull ghcr.io/haliskilic/ser2netweb:latest`
(or `:3.2`, `:3.2.0`); `docker-compose.yml` uses it. Up to 2.9.x the image was
`ghcr.io/haliskilic/ser2net`: that image no longer exists (since 2026-11-13 a pull of it
fails, and the 2.x images are no longer on GHCR), so change the image to
`ghcr.io/haliskilic/ser2netweb`;
moving a 2.9.x container or compose file over: [`docs/DOCKER.md`](DOCKER.md#upgrading-from-29x).
The same image, by digest and with the same tags, is on Docker Hub as
`docker.io/haliskilic/ser2netweb` (`docker pull haliskilic/ser2netweb:latest`). Between releases `:latest` and `:X.Y`
are rebuilt on a newer Debian/Python base when it changes (weekly check; `:X.Y.Z` stays as
released) — see [`docs/DOCKER.md`](DOCKER.md).
Inside the container the UI binds to `0.0.0.0` (set via `SER2NETWEB_BIND_IP` /
`SER2NETWEB_PORT` — the interactive picker can't run headless; `SER2NETWEB_BIND_IP=*` is every
interface, IPv4 and IPv6). Publish each mapping's port
too (a new mapping gets 4001), or use the host network. A serial device's group is taken
from the device itself, so `--group-add` isn't needed for the usual device names. The
process never runs as root: as the `ser2netweb` user (uid 10001), or as the owner of a
bind-mounted `/data` folder (or the `--user` given); a `/data` volume written by an older (root-running)
image is taken over on the first start, and in a bind-mounted folder the files an older
image wrote as root are handed to the folder's owner, so upgrading needs no manual step
(but on the host network with a mapping port below 1024: `SER2NETWEB_LOW_PORTS=1`, see
[`docs/DOCKER.md`](DOCKER.md#ports-and-networking)).
The image has a `HEALTHCHECK` (`ser2netweb --healthcheck`). Behind a reverse proxy,
`SER2NETWEB_PUBLIC_URL` and `SER2NETWEB_TRUSTED_PROXIES` set what Settings → Reverse proxy does
([`docs/REVERSE-PROXY.md`](REVERSE-PROXY.md)). Details:
[`docs/DOCKER.md`](DOCKER.md).

### Moving from the classic ser2net
Coming from the classic `ser2net` daemon (the distribution package)? Import its
`/etc/ser2net/ser2net.yaml` or `/etc/ser2net.conf` in **Settings → Mappings export /
import**: the preview shows each connection as the mapping it becomes, which come in
disabled and why, and what works differently. Before you apply it (that starts the enabled
mappings):
- stop and disable the classic daemon (`sudo systemctl disable --now ser2net`), which holds
  the same ports and devices (its unit is `ser2net.service`, ser2netweb's
  `ser2netweb.service`: both can stay installed);
- give the service `CAP_NET_BIND_SERVICE` for ports below 1024, or move them up (the classic
  daemon usually ran as root; *Ports below 1024* under Run as a service);
- check the TLS / client certificate rows and the ones that came in disabled.

A mapping keeps its serial device open, so an open string goes out once when the port opens
(not for each client) and other programs can't use the device between sessions; tick **Open
the serial port only while a client is connected** on a TCP server mapping for what the
classic ser2net did. The steps,
what differs and an option table: [`docs/MIGRATING-FROM-SER2NET.md`](MIGRATING-FROM-SER2NET.md).

---

## Usage

- **Add mapping:** name, type (Serial↔Network / Serial↔Serial), serial port +
  parameters, network mode (server/client/udp), protocol, bind/remote IP:port, access
  rules.
- **Start/Stop/Restart/Copy/Delete:** per row. Stop and Restart ask first while clients
  are connected (they are disconnected; a stopped mapping stays stopped); Delete removes
  the mapping's log and trace files too, once the delete is saved as default (every change
  of a mapping is live until then: [Live and default settings](#live-and-default-settings)).
  **Copy** makes a disabled copy named
  `<name> (copy)` (`(copy 2)`, …) on the next free port (for its transport and address,
  not one of ser2netweb's own; searched downwards past 65535), with no MQTT client ID, the
  base topic `<topic>-copy` (`-copy-2`, …) and a Sparkplug B edge node ID made from its
  new name, so it can run next to the original once its serial port is changed.
  A save, Start or Restart whose mapping doesn't start says why in one notice (with what
  to do when another program listens on its port, and, while a listener is retried, that
  it starts as soon as it can listen there).
- **Edit:** an edit form opened before the mapping changed (another user or tab, a start or
  stop, the REST API) is not saved: it comes back with your values and a note, and saving
  it again replaces the changes. A form whose mapping was deleted meanwhile comes back as a
  new mapping. **Apply** changes the mapping live; **Apply and save as default** also makes
  it the default the next start runs; when the mapping has a live change, the form shows
  its differences from the default and **Back to default**.
- **The row's buttons** (3.8.0): **Console** and **History** for every role; **Start** /
  **Stop** / **Restart**, **Edit**, **Copy** and **Delete** for operators and admins. The
  mapping's log and its trace files are tabs of **History** (they were the row's **Log** and
  **Trace** buttons before 3.8.0, and **Console** was **Monitor**). A mapping with a
  bootloader also shows operators and admins its type, its status and a **Bootloader**
  button: see [Bootloader environment](#bootloader-environment).
- **Console:** live serial terminal in the browser (xterm.js); operators type to the
  device on network mappings that aren't read-only (a Modbus gateway's console only
  watches its bus, and opens in the hex view); their console's **Send BREAK** puts the
  serial line in the break condition for 0.25 s, as a telnet client's BREAK does (audited
  as `mapping_break`). The hex view shows both directions; viewers
  see only what the device sends. When the mapping stops or restarts, the console says so
  and connects again by itself; a browser that doesn't keep up is told how many bytes it
  missed. For a device that sends Turkish (or other) letters in a single-byte code page,
  set the mapping's *Console text encoding* (UTF-8 by default; ISO-8859-9, Windows-1254,
  CP857, ISO-8859-1, Windows-1252, CP437): the console shows its text with it and sends
  what is typed with it, and the hex view's text column too. The bridge passes the bytes
  unchanged either way. Next to an operator's console, the **Commands** panel keeps saved
  commands and sequences, runs them on the server (on several mappings at once too) and
  sends files with XMODEM / YMODEM: see
  [Console commands and sequences](#console-commands-and-sequences).
- **History:** a panel with three tabs. **Traffic history**: the mapping's sessions and
  events, recorded as they happen ([The History tab](#the-history-tab)). **Log**: the
  mapping's log, what ser2netweb did with it — starts and stops, clients connecting and
  leaving, errors and warnings (newest first, refreshed every 5 s while the tab is shown,
  persists across restarts; `logs/<id>.log`). **Trace files** (operators: traces hold what
  is sent to the device): see below. The Log and Trace files tabs are loaded the first time
  they are shown; the arrow keys move between the tabs.
- **History → Trace files** (operators): the mapping's trace files, to list, download and
  delete (one file or all, audited). **Timed recording:** for a mapping whose trace is off,
  *Record* traces it for 15 minutes, 1 hour or 24 hours and then turns the trace off by itself —
  for catching a fault without leaving a trace on that fills the disk. Clients stay
  connected (the mapping is not restarted), the traffic goes to
  `traces/<id>-capture.log`, *Stop now* ends it early, and the end time is stored
  (`options.trace_until` in `config.json`), so a restart neither loses nor prolongs it. A
  mapping whose *Trace file name* is set is traced all the time and is never turned off
  by this. Starts, stops and the automatic end are in the audit log.
- **Settings:** change password, **two-factor sign-in**, **web UI access** (login required /
  open access with a role), admin TLS (provide paths, upload the files or generate self-signed; a previous
  generated pair is kept as `*.bak`; new connections get it at once, no restart),
  generate/revoke **REST API tokens** or change the first token's role only (a one-time
  token has a Copy button), **Mappings export / import** (JSON; an import is live),
  **Configuration backups** (restore a saved `config.json`; *Reload config.json*: both set
  the defaults, a live change is kept), **Retention**, and the
  **name of this instance** (Admin interface; or `SER2NETWEB_NODE_NAME`): notifications, the
  browser tab, the top bar and the LAN cluster's fleet view use it instead of the host name,
  which instances on one machine share; the generic JSON webhook also gets `hostname` and
  `instance_id`. The Admin interface panel shows the address and protocol the UI serves, a
  changed address in `config.json` that waits for the next start, and how this installation
  changes it (Docker: `SER2NETWEB_BIND_IP` / `SER2NETWEB_PORT`; Windows service: reinstall with
  `--reconfigure`; else a start with `--reconfigure`). A saved form returns to the page at
  its own section, which says what was done (`303` to `/settings#<section>`); a reload or
  Back does not post it again (no second token, no second restore). A refused form (`400`)
  keeps what was typed, with the reason (passwords and keys are typed again). A TLS change
  that switches the UI between HTTP and HTTPS answers with the page itself, which names the
  address to continue at. The two-factor sign-in page works the same way.
- **/metrics:** Prometheus-format metrics (a web UI session; with the REST API token:
  `/api/v1/metrics`, see REST API): per mapping whether it is enabled
  (`ser2net_mapping_enabled`: 0 for a mapping stopped on purpose, so it is not mistaken for
  one that failed), whether it runs, its state (`ser2net_mapping_state`, one series per
  state, 1 for the current one), its clients, bytes in / out / dropped, reconnects (of
  those, failed opens of the serial port, `ser2net_mapping_open_failures_total`, and losses
  of the open port, `ser2net_mapping_device_lost_total`) and dropped slow clients (a
  connect-out mapping also whether its link is up, `ser2net_mapping_link_up`, and its
  failed connect attempts, `ser2net_mapping_connect_failures_total`); for the process the
  version (`ser2net_build_info`), its start time (`ser2net_start_time_seconds`), its open
  files and their limit (`ser2net_open_fds`, `ser2net_fd_limit`, POSIX), the admin UI's
  connections, TLS handshakes in progress and waiting for one to end, the connections
  refused right after accept (`ser2net_connections_refused_total`, by reason), the data
  folder's disk (`ser2net_data_free_bytes`, `ser2net_data_size_bytes`) and what traces and
  logs take there (`ser2net_traces_bytes`, `ser2net_logs_bytes`); when the TLS
  certificates in use end (`ser2net_tls_certificate_expiry_seconds`, Unix time: the admin
  UI's and each enabled TLS mapping's; also `certificates` in `/api/v1/status`, with the
  days left); for a Modbus gateway's
  polled units whether each answers (`ser2net_modbus_unit_up`) and its failed reads
  (`ser2net_modbus_unit_poll_errors_total`); for a mapping that publishes to MQTT whether
  it is connected to its broker (`ser2net_mqtt_connected`) and the messages it could not
  hand to it (`ser2net_mqtt_messages_dropped_total`); also `ser2net_up`, the steps of the system clock seen since the start
  (`ser2net_clock_steps_total`), the number of
  mappings (`ser2net_mappings_total`), whether a mapping is past its no-data alarm
  (`ser2net_mapping_no_data`) and the event loop's late heartbeats
  (`ser2net_event_loop_stalls_total`, its lag `ser2net_event_loop_lag_seconds`). Every
  series has its `# HELP` and `# TYPE` line. Without a session a scraper gets `401` (a browser is sent to
  the sign-in page), and successful scrapes are not written to `all.log`.

### Serial ports shared with other programs (Linux)

Nothing keeps other programs off a serial port unless all of them lock it, and the kernel
console, a login prompt and ModemManager use a port without asking. ser2netweb then shares
the port's bytes with them (stray characters, Modbus timeouts), and a login prompt hangs
the port up whenever it restarts. The dashboard's *Detected serial ports* list marks such
ports (**kernel console**, **login prompt**, **ModemManager**, and **no access** for a port
ser2netweb may not open), and
a mapping that has one open says so under its state (a port hung up and reopened at once
is counted there as well).
- **Kernel console, login prompt** (a Raspberry Pi's GPIO UART, a VM's serial console): on
  a Raspberry Pi run `sudo raspi-config` → Interface Options → Serial Port, and answer *No*
  to the login shell and *Yes* to the serial hardware. Elsewhere remove `console=ttyS0`
  from the kernel command line, and turn the login prompt off:
  `sudo systemctl mask --now serial-getty@ttyS0.service`.
- **ModemManager** (desktop Ubuntu / Fedora; USB CDC `ttyACM*` devices such as an Arduino):
  tell it to leave the device alone with a udev rule, for example
  `/etc/udev/rules.d/99-ser2netweb.rules` with
  `ATTRS{idVendor}=="2341", ENV{ID_MM_DEVICE_IGNORE}="1"`, then
  `sudo udevadm control --reload && sudo udevadm trigger`.
- **Permission denied:** the dashboard names the group the device belongs to and what is
  missing (see Requirements); **busy:** the mapping of this ser2netweb that has the port open,
  or the kind of lock another program holds.

More — a table from what the dashboard shows to the cause, groups, udev rules, stable
device names, finding who holds a port, brltty and the Raspberry Pi UARTs (the Pi 3/4 mini
UART has no parity: Modbus RTU 8E1 needs the PL011) — in
[`docs/LINUX-SERIAL.md`](LINUX-SERIAL.md).

## Live and default settings

A change of a mapping or a CAN bus applies at once and is **live**: the mapping form, the CAN
bus form, a running bus's settings panel, start, stop, restart, Copy, Delete, an import, a
cluster node's remote edit and the REST API's POST / PUT / PATCH / DELETE. `config.json`
keeps each mapping's and bus's **default**, what ser2netweb runs after a restart. Until a
change is **saved as default**, a restart (an update's too) goes back to the default. Every
other setting (accounts, tokens, the Settings sections, port pools, …) is saved at once, as
before; `config.json`'s format is unchanged.

- **What shows it:** a row with a live change has a **Live change** badge (**Added live**:
  it exists live only); a mapping or bus deleted live stays in its list as a greyed
  **Deleted live** row, since `config.json` still has it. A banner above the list counts them
  ("3 live changes of the mappings are not saved as default: they are lost when ser2netweb
  restarts") with **Save all as default** and **Back to default**; the dashboard's banner
  also points at the CAN buses' live changes. The mapping form, a CAN bus's form and its page
  show the **Differences from the default** (the setting, its default, its live value; a
  password only as changed).
- **Saving and going back:** per row **Save as default** and **Back to default** (each asks
  first), and in the forms **Apply** (live) or **Apply and save as default** (both at once;
  when the save is refused, the change stays live and the notice says why). *Back to
  default* puts the default back and what runs follows at once: a mapping added live is
  deleted, one deleted live comes back, a CAN bus whose adapter settings were set live starts
  afresh with the default ones. Whoever may change a mapping (operators) may save it or put
  it back; a CAN bus's need an admin, as its edits do (its settings panel stays
  operator-when-allowed).
- **Clashes:** what is saved or put back is held to the rules an edit is (ser2netweb's own
  ports, port pools, a serial port another enabled mapping uses, the admin UI's TLS key, MQTT
  client IDs and topics), and what is saved alone has to fit the others' defaults. If mapping A moved live
  to the port mapping B's default still uses, saving A alone is refused, naming B: save B as
  default too, or all of them. Going back is checked against the others' live versions the
  same way.
- **Files:** a live delete keeps the mapping's log and trace files (a CAN bus's folder with
  its databases and replays) until the delete is saved as default, so *Back to default*
  finds them; a mapping or bus that exists live only goes with its files when it is deleted
  or put back to default. A CAN bus's database file detached live stays while the bus's
  default attaches it (`"kept": true` in the REST answer) and goes once neither does. A
  timed capture's end is kept in the default too (it survives a restart as before).
- **Restart, reload, restore, update:** a restart runs the defaults; the live changes it
  drops are named in the log and in the audit log (`live_changes_dropped`). A reload of
  `config.json` (SIGHUP, `--reload`, *Reload config.json*) and a backup restore set new
  defaults: a mapping or bus without a live change runs its new default, one with a live
  change keeps it (and shows it against the new default); a reload whose defaults would clash
  with a live change kept is refused, naming it. An update's *Install* lists the live
  changes it would drop ("N live changes are not saved as default and will be lost") and
  goes on with *Install anyway*; the mode *Automatic* installs all the same and its log line
  says how many it dropped.
- **Import:** an import (Settings, `POST /api/v1/import`, a backup's mappings only) is live
  too: save it as default to keep it after a restart. The port pools it brings are saved, and
  so are the bootloader settings of its mappings (3.9.0: an admin's import).
- **REST API and cluster:** `GET /api/v1/live-changes`, `.../save-default`, `.../revert`
  ([REST API](#rest-api)); the fleet view shows a peer's live changes with the same buttons
  (a peer running 3.4.0 or later: [LAN cluster](#rest-api-and-lan-cluster)).
- **Audit log:** a live edit keeps its record (`mapping_save`, `api_mapping_patch`,
  `can_bus_update`, …) with `(live)` after its detail; saving and going back are
  `mapping_save_default`, `mapping_revert`, `can_bus_save_default`, `can_bus_revert`,
  `live_save_all`, `live_revert_all` (the REST API's with `api_` in front).

## Traffic history of serial and network lines

Every mapping keeps a traffic history (on by default, 100 MB per line, `data/history/`):
who talked on the line, when, and what went to the device and came back. This section says
what a serial or network line records and how a part of it is played back as a virtual
device; the History tab, the downloads, the size settings and the permissions are described
with the history itself.

### What is recorded

**Sessions.** Each party that talks on a line is a session with a number of its own (the
numbers go on across restarts); session 0 is the device side itself. A session records its
kind, its address (`ip:port`), the user, its role and whether it may write, and when it
closes why and how many bytes went each way (*in*: what it sent towards the device, *out*:
what it was sent). A party that connected while the line had no history yet (the history
turned on later, off and on again, a slow start) gets its session with its first recorded
bytes (or, for one that only watches, with the first it is shown), marked `resumed`: what
it sends is never recorded as session 0. The close of a resumed session has `resumed_at`:
its byte counts are those of the whole connection. A history turned on starts with its
`history-on` event.

| Kind | Who | User |
|---|---|---|
| `raw`, `telnet`, `rfc2217` | a TCP client of the mapping's port | — (`tls_subject`: a TLS client certificate) |
| `tls` | the same over TLS (`protocol` says which) | — (`tls_subject`) |
| `connect-out` | the link of a connect-out mapping to its target | — |
| `udp` | each sender of a UDP mapping (ends after 2 minutes without a datagram, or the peer timeout); at most 20 new senders a second get a session of their own, the datagrams of the others share one (`many senders`, their number counted) | — |
| `modbus-tcp` | a Modbus/TCP master of a Modbus gateway | — |
| `mqtt`, `sparkplug` | the writes from MQTT (`<base_topic>/tx`, a point's `/set`) or Sparkplug B DCMDs | — (the broker's clients are the broker's to know) |
| `console` | the web console (may write: operators and admins) | the signed-in user |
| `web` | a hex view, or the mapping form's Modbus test read | the signed-in user |
| `job` | a console command, sequence or file transfer, or a bootloader environment job, while it runs (`job`: its id; what it sends, its BREAKs, what it got) | who started it (an account or a token) |

**Traffic.** What reaches the serial port is recorded as *to the device*, in the name of the
session that sent it; ser2netweb's own (the poll string, `openstr`, `closestr`, a Modbus
gateway's poll, a pulse's off-write, a safe value) is session 0. What the device sends is
*from the device*, session 0 (every client got it). A Modbus gateway's reply goes to one
requester: it is recorded in that session's name, with the unit id the master sent and its
transaction id, and so is its request; bytes no request waited for are marked *dropped*. A
serial-to-serial bridge records *A>B* and *B>A*. Recorded traffic is stored as it went,
passwords typed to a device included (no redaction). Each chunk keeps the time it was read
or written; the capture points hand the traffic to the history in batches (every 250 ms or
128 KB), which moves no timestamp. What was collected goes to the history it was collected
for, before anything done to it: a clear removes what was sent just before it, a new size
or turning the history off comes after that traffic. While a line's history is off nothing
of it is collected; a crash loses at most the last batch.

**Line events**, each with the user who caused it where there is one, and how that user
acts next to the name (`auth`: `local`, `ldap`, `oidc`, `anonymous`, `token`, `cluster`;
`via`: the node of a cluster call). An account is shown by its name, a REST API token as
`api-token:<name>`, a cluster node's user as `ali (via nodeA)` with `auth` `cluster`: an
account that is merely named so shows its own `auth`.

| Event | When |
|---|---|
| `port-open`, `port-close`, `port-error` | the serial port opened (device, settings), closed, could not be opened or went away (`lost`); a failed open is recorded once per error, not at every retry |
| `serial-setting` | an RFC 2217 client changed a setting or line (setting, value, what it was; `refused` when the port did not take it), in its session's name, or a job set DTR or RTS (a board's reset), in the job's; `serial-settings-restored` after the client left |
| `break` | a serial BREAK (a telnet client's, the web console's, a job's) |
| `kick`, `refused` | a client kicked to make room (in its session's name), a connection or datagram refused by the allow-list, at max connections or with the port not open: at most one a minute per address and reason and 20 a minute per line; how many were held back (`held`) and from how many addresses is recorded with the next one, or when the minute is over (`why`: `held back`, with `repeated` and `repeats`: the addresses that retried most), so senders that are not let in can't fill the history |
| `write-refused` | a write refused: from MQTT or Sparkplug B (read-only, invalid, too long, busy), a request a read-only Modbus gateway refused, the input of a client that may only listen; bytes or a BREAK discarded while a job holds the port (`why` `held`, `job`: its id, `source`, `bytes`), once per session and job: the totals are in the job's `hold-end` |
| `live-change`, `start`, `stop`, `restart` | a mapping created, changed or deleted (live; also by an import, a reload of config.json, a backup restore and a restore from the change history: `via`, `version`), started, stopped, restarted; a save of the form with nothing changed records nothing |
| `save-default`, `revert` | a live change saved as default or put back |
| `capture-start`, `capture-end` | a timed capture began, was stopped or ran out |
| `replay-start`, `replay-client`, `replay-end` | a replay of the line (below) |
| `job-start`, `job-end` | a console command, sequence, file transfer or bootloader environment job began or ended, in its session (`job`, `job_kind`, `title`; the end: `state`, `reason`, `detail`, `bytes_sent`, `discarded`) |
| `hold-start`, `hold-end` | a job took the port for itself or let it go; the end says what the other writers sent meanwhile and lost (`discarded`: bytes; `sources`: by whom, with bytes, BREAKs, setting changes, messages) |
| `content-match`, `content-rule-off` | a content alert's rule matched (since 3.6.1), at the time of the traffic it matched: `rule` (its name, else its pattern shortened), `rule_index` (from 0), `match` (`text`, `regex`, `hex`), `direction` (`from_device`, `to_device`; on a serial-to-serial bridge `from_device` is what port A sent); no excerpt, since viewers see line events. At most 10 per rule in 10 s of traffic; what a rule had more is recorded when its 10 s are over (`why`: `held back`, `held`), and at most 60 a minute per line (then one `held back` with `held` when the minute is over); a rule switched off (`reason`) — see [Content alerts](#content-alerts) |

The events of a change of the configuration are written once config.json has the change: a
deletion or a save that fails records nothing. Saving a deletion as default records nothing
either (the mapping's line is closed by then; its live deletion was recorded). A clock step
of the system clock and the gaps (traffic that could not be recorded) are recorded by the
history itself. A deleted mapping keeps its history: it is listed as deleted, with its name,
until an admin deletes it. Changes of a device's modem lines (CTS, DSR, CD, RI) are not
recorded.

For other features, `ser2netweb/history/capture.py` has the helpers that record into a
line: `record_event(state, "m-<id>", what, user, **details)` (also `mapping_event`,
`bus_event`) and `Session(line_of(state, key), kind, peer, user, role)` with `to_device()`,
`received()` and `close(reason)`.

### Replay as a virtual device

A time range or one session of a mapping's history can be played back on a temporary TCP
port, where ser2netweb answers as the recorded device: to try a client program, a SCADA
configuration or a script without the device. **Nothing is sent to the serial port.**
Operators and admins start and stop replays; viewers see the list without the ports and
addresses (the port gives the recorded traffic to whoever may connect); at most 8 run at
once, and their indexes and what they keep in memory share 64 MB.

- **Timed:** each client that connects gets the device side as it was recorded, from the
  start: with the recorded gaps, faster or slower (*Speed*: 2 = twice as fast), or as fast
  as possible (*Speed* 0); with *Loop* again and again (a pass takes 0.1 s at least). The
  range is fixed when the replay starts. It is read from the history as it plays, once for
  all its clients and passes (up to 8 MB of it is kept; a longer range is read on by each
  client), and paced by what the client takes; records due within 10 ms of each other go
  out together. What the client sends is ignored; a client that closes its sending side
  (`nc -N`, `socat -u`) still gets the stream, and counts against the max connections while
  it does; one that got nothing for the idle time since it stopped sending is let go.
- **Request/response:** for polled protocols. What went to the device from one session, up
  to the device's answer, is a request (its chunks less than 50 ms apart, at most 4 KB),
  what came back before the next request or a second's silence the answer (at most 64 KB);
  a request the device did not answer is left out, never joined to the next one. When a
  client sends bytes that begin with a recorded request, the longest one there is answered
  with its recorded answer (when it was answered several times, the next answer each time,
  in the recorded order, round and round), then the next request in what it sent: two
  requests in one packet are both answered; bytes no request starts with are skipped; a
  request that no longer one begins with is answered at once, one that begins a longer
  request waits 0.2 s for the rest; a client that sends 1 MB that matches nothing is
  disconnected; a client that reads its answers more slowly than it asks gets them as fast
  as it reads. Matching takes the same short time for every byte a client sends, whatever
  was recorded. The requests are indexed when the replay starts, one replay at a time on a
  node (at most 32 MB of memory, each different answer kept once, 30 seconds and 64 MB of
  recorded traffic; a longer range indexes its first part and says so; a start given up
  stops its indexing). On
  a Modbus gateway's line the port speaks Modbus/TCP: each recorded request (the unit the
  master sent, the PDU) is paired with the reply that went to the same session and
  transaction; a request without one (an offline unit, a broadcast, a timeout) stays
  unanswered; a client's request gets the recorded reply under its own transaction id, a
  broadcast write its echo (as the gateway answers it), one never recorded exception
  0x0B.
- **The port.** An enabled mapping that listens itself (a TCP server, a UDP mapping without
  a fixed reply address): the replay listens like it (its bind address, IPv4 and IPv6 when
  it takes both, its allowed client IPs, a TCP server's TLS certificate). A mapping that
  does not (connect-out, a UDP mapping with a reply address, a serial-to-serial bridge, a
  disabled mapping) and a deleted mapping's history (kept until an admin deletes it):
  **127.0.0.1 only**. Either way an admin may give a bind address together with allowed
  client IPs instead (a TLS mapping's replay keeps its TLS). The replay closes when no
  client has been connected for the idle time (10 minutes by default), after its time limit
  (1 hour by default, 24 hours at most), when its mapping is deleted, enabled or disabled,
  or changes where it listens (address, allowed client IPs, TLS), when a mapping is set to
  its port, when the line's history is deleted, and when the history no longer has the start
  of what it plays (a smaller size, or the history going round): what it keeps in memory
  never outlives the history.
  *Port* 0 takes any free port; a port of the web UI, a port pool, a CAN bus's service,
  another mapping or another replay is refused.
- **Where:** the Replay box of a mapping's History tab (a session or the range shown can be
  replayed from there), and the REST API (feature `history-replay`, operator tokens to start
  and stop):
  - `POST /api/v1/history/m-<id>/replay`, body `{"from": …, "to": …, "session": 3,
    "mode": "timed", "speed": 1, "loop": false, "port": 0, "idle_s": 600, "max_s": 3600}`
    (all optional; times in RFC 3339 or epoch ns; `mode` `timed` or `reply`; an admin
    token may add `"bind"` and `"allowed"`): 201 the replay, with its `port` and
    `address`; 400 invalid, 403 `bind` without an admin token, 404 no such mapping, 409
    `busy`, `empty` (nothing to replay there), `port`;
  - `GET /api/v1/replays` (`?line=m-<id>`): the replays running and the last 50 ended (a
    viewer token gets no port or address); `GET /api/v1/replays/{id}`: one, with each
    client's progress; `POST /api/v1/replays/{id}/stop`: stop it.
- **Recorded:** `replay_start` (with the address), `replay_stop` (by the user) and
  `replay_end` (idle, time limit, the mapping deleted or changed, its port taken by a
  mapping, the part of the history it replays dropped, the history cleared or deleted) in
  the audit log;
  `replay-start`, `replay-client`, `replay-end` in the line's own history, without the port,
  its address or the clients' addresses (viewers read the history; the clients' addresses
  are in the app log).

## Console commands and sequences

Next to a mapping's console (**Console**), the **Commands** panel keeps commands and
sequences that run **on the server**, not in the browser: closing the page doesn't stop a
sequence, and the REST API runs the same ones. Operators and admins see it on a console
that types to the device (a network mapping that is not read-only and not a Modbus gateway);
viewers can't write to a device, so they have no commands.

![A console's Commands panel: a saved command sent and the sequence "Set network address" run, its steps in the jobs](screenshots/13-console-commands.png)

**Three lists**, kept in `config.json` (`console_library`; written at once, not a live
setting: a restart, *Back to default* or a reload never takes a command back):

| List | Who sees it | Who edits it |
|---|---|---|
| **Shared** | every operator and admin | admins |
| **This mapping** | every operator and admin | operators and admins |
| **Mine** | only that account, from any browser (and its personal access tokens) | that account |

Deleting an account deletes its own list; deleting a mapping (saved as default) deletes
its list; the dashboard's **Copy** of a mapping copies its list to the copy (the shared and
personal lists stay as they are) — unless the library would then be over its 5 MB, when the
mapping is copied without its commands and a warning says so.

**A command** sends text (with a line ending: CR, LF, CR LF or none), hex bytes or a key —
Ctrl-A … Ctrl-Z, Esc, Enter, Tab, Backspace, Delete, Space or **BREAK** (a serial BREAK) —
at a click. With *Repeat every* it is sent every N seconds (0.1 to 86400) for as long as
chosen when it starts — 1 hour unless told otherwise, 24 hours at most, and optionally at
most a number of times; the job shows when it ends — or until its button is clicked again,
the job is stopped, the mapping stops, or a few seconds after its user's last console of
that mapping closed. A command writes like any client: it doesn't hold the port.

**A sequence** is a list of steps, with options:
- **send** text (each of its lines followed by the line ending), hex bytes or a key;
- **wait for** a text or a regular expression, within a timeout (*Wait timeout* by
  default); a wait looks at what the device sent after the last send or the last match;
- **verify**: a text or a regular expression must be in what the device sent since the last
  send, within the timeout (it may be what a wait matched already);
- **delay** N seconds;
- **Stop when the device sends**: texts or regular expressions (`re:` in front) that fail
  the run at the step running when one comes (`Unknown command`, `## Error`);
- **pacing**: a pause after each character and after each line, for a device that loses
  characters at full speed;
- **echo check**: before a line's ending goes out, the device must have echoed the line as
  sent; a wrong echo is erased with backspaces and the line sent once more, then the step
  fails (the command never ran);
- **parameters**: `{ipaddr}` in a send, a wait or a verify is asked for when the sequence
  runs (text, a whole number, an IPv4 or MAC address, hex digits or one of a list; an
  optional pattern the value must match; a default). A value can't hold control
  characters (so it can't add a second command), and in a regular expression it is matched
  literally. *Preview* shows every step with the values filled in, as it will be sent.

The editor has a row per step and per parameter, and the item's **JSON** (to copy it
elsewhere or to the REST API). A U-Boot example:

```json
{"kind": "sequence", "name": "Set the IP address", "echo": true,
 "errors": [{"text": "Unknown command"}, {"regex": "## Error.*"}],
 "params": [{"name": "ipaddr", "kind": "ipv4"}],
 "steps": [{"type": "wait", "text": "Hit any key to stop autoboot", "timeout_s": 30},
           {"type": "send", "key": "space"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "setenv ipaddr {ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "printenv ipaddr"},
           {"type": "verify", "text": "ipaddr={ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "saveenv"},
           {"type": "verify", "text": "OK", "timeout_s": 10}]}
```

An item is at most 1 MB (its JSON) and the three lists together at most 5 MB; more is
refused (413) with a message. A change that makes the library smaller is always saved (a
library over 5 MB, from a hand edit or a restored backup, can be cleaned up).

**Regular expressions** (waits, verifies, error patterns, parameter patterns) are compiled
and run in a separate worker process, never in ser2netweb's own: compiling one may take
250 ms and each match 100 ms of processor time, and a sequence's expressions are at most
64 KB together. When an item is saved, its expressions are tried on test texts and one that
is not valid or too slow (`(a+)+b`, `(\w+\s?)+=> $` …) is refused with a message; a preview
or a run refuses one that is not valid and a parameter value whose pattern takes too long,
and a wait, verify or error pattern that takes too long on the device's output fails its
step (*a regular expression was too slow on the device's output or is not valid*). If the
worker process ends or can't be started, the step fails with *regular expressions could not
be run*. As the device's output grows, a wait looks again from 8 KB before where it looked
last; when its time is up it looks once more over everything since it began, so a match
longer than 8 KB that came in pieces is found then, at the end of the timeout.

**While a sequence runs it alone writes to the device** (so does a file transfer). The
start pane lists who else may write now; meanwhile what TCP and UDP clients, web consoles
and the poll string send is discarded, an MQTT write (`<base topic>/tx`) is refused with
`error: … holds the serial port` on `…/tx/result`, a serial BREAK and an RFC 2217 change of
the line settings (baud rate, parity, flow control, DTR / RTS) are not applied (answered as
on a read-only mapping), a port pool hands its new clients to the other mappings, and a
command or sequence started meanwhile is refused (REST: 409 `busy` with the job's id). What
a client's leaving puts back on the line — an RFC 2217 client's settings (*restore on
disconnect*), a BREAK it left on — and the mapping's own close string (the last client left)
and open string (the port was reopened) wait until the job ends and its last bytes have
left the port, then go in the order they came (the close string only if no client came back
meanwhile), so the job keeps the line as it began with it; a job started right after waits
for that too. Everyone keeps receiving what
the device sends. The job's result counts what was discarded or refused by source. (A Modbus gateway, the only mapping with Sparkplug
writes, runs no sequences.)

**Jobs:** the panel shows the mapping's jobs with their state (queued, running, done,
failed, stopped, interrupted), the step running, each step's result (where and why one
failed: a timeout, a verify that found nothing, a wrong echo, an error text, the port not
open, the mapping stopping) and **Transcript**: what was sent and received, with times, as
a text file. A running job keeps its last 1 MB of transcript in memory; once it ended, its
result and transcript are written to `jobs/` in the data folder (gzip) and kept across
restarts: the last 500 jobs or 200 MB, whichever comes first, the oldest go first. A job
that was running when ser2netweb stopped (a crash, a power cut) is listed as
*interrupted* after the next start (its transcript is lost). A mapping that stops or
restarts ends its jobs; a repeating command also ends when whoever started it may no longer
write (the account deleted or made a viewer, its REST token deleted or expired, the personal
access token it was started with deleted, expired or switched off with all of them, open
access switched off). Transcripts and the values of parameters are kept as they are — nothing is
masked, a password typed by a sequence included — as in traces and the traffic history:
whoever may read them (operators and admins) sees them. The jobs list shows every job to
every operator, also the steps of a sequence from someone's personal list (the hex view
shows them what it sends anyway): a personal list keeps the definition to its account, not
what a run of it sends.

**Several mappings at once:** *Several mappings…* runs a saved sequence on the chosen
mappings at the same time (32 at a time, up to 256), each with its own values: type them
in the table, or paste or load a CSV (a header row with `mapping` — a mapping's id or name
— and the parameters, a row per mapping; UTF-8: save a spreadsheet's CSV as *CSV UTF-8*,
or Turkish letters in names come out wrong), which fills the table. Every row is checked
first; a wrong one refuses the whole run. The result has a line per mapping: done, or the
step it stopped at and why.

**Send a file:** *Send a file…* sends a file of up to 64 MB with **XMODEM** (128-byte
blocks, with the checksum or CRC-16 as the receiver asks), **XMODEM-1K** (1024-byte
blocks, CRC-16) or **YMODEM** (the file's name and size first; several files in one batch).
Start the receiver on the device first (U-Boot: `loadx`, `loady`; it then waits for the
file): the transfer waits 60 s for it. A block the receiver refuses or doesn't answer is
sent again (10 times at most) — only a NAK or no answer sends it again, any other byte (a
receiver's "C" that crossed the first block, line noise) is skipped, and when a block that
went twice is acknowledged the answer to its other copy (a start NAK that crossed it, an
acknowledgement that came just after the timeout) is waited for — the block's time on the
line plus 0.25 s — and dropped, so no answer is taken for the next block's (this assumes a
receiver that answers a block it already has at once, as U-Boot's `loadx` / `loady`, `rx` /
`rb` and common bootloaders do); the transfer is *done* only once the receiver acknowledged
every block and the end; **Stop** cancels it
(CAN CAN to the receiver), and so does a receiver that cancels. A line that loses bytes of
a binary file — XON/XOFF flow control, fewer than 8 data bits — is refused before the file
is uploaded. The progress shows in the job; the upload is deleted once sent (`transfers/`
in the data folder holds it meanwhile; one file goes straight there, the files of a YMODEM
batch pass through the system's temporary folder first).

**Audit log:** every run and transfer is recorded when it starts and when it ends, with
who, the mapping, the command or sequence, the values and the result (`console_run`,
`console_run_end`, `console_repeat`, `console_transfer`, `console_bulk`, `console_job_stop`,
`console_library_add` / `_update` / `_delete`; the REST API's with `api_` in front); the
mapping's log says when a job holds its port. Feature builders: `ser2netweb/sequences/`
documents the step engine, the jobs and the writer hold as a reusable API.

## Change history

Every change saved to `config.json` keeps the file as a configuration backup (the newest 50;
with *Retention* older ones go, never the newest 5; besides them the versions an admin
keeps): each one is a **version** of the defaults. **Change history** (Settings → *Change history*, a mapping's form, a CAN bus's page)
lists them newest first, next to **Live** (what runs now, with the
[live changes](#live-and-default-settings)) and **Default** (what `config.json` holds, what a
restart runs):

![Change history: the versions with who wrote them, and what changed between two of them](screenshots/14-change-history.png)

- **When, who, what:** each version's time (UTC), the release that wrote it, what changed
  from the version before it (each mapping and CAN bus added, deleted or changed, each
  settings section) and who wrote it, noted as it is written (`backups/authors.json`): the
  account and how — the web UI (with the request), a REST API token (its name), another
  cluster node (and who acted there), the command line, a SIGHUP, ser2netweb itself (the
  start, an account that expired), or `config.json` edited outside ser2netweb (kept before a
  save replaced it). A version written before 3.6.0 has no author noted: it shows the audit
  records written within seconds of it instead (`mapping_save_default`,
  `config_backup_restore`, …; no sign-in, read or download). The Live row lists the audit
  records of its live changes. A reload of `config.json` (SIGHUP, `--reload`, *Reload
  config.json*) keeps the file it applied as a version too. A timed capture's begin and end
  take no version of their own when nothing else changed (they update the newest, which
  keeps its time and author). A mapping written by hand without an `id` gets one derived
  from its kind, name, serial port(s) and network port (a CAN bus: from its name and
  adapter; a periodic frame or alert rule: from its content), the same at the start, at a
  reload, in a restored backup and in the history, also after edits or deletions of the
  other items, so its versions compare and restore alike; changing one of those settings
  gives it another id. Any change saved here writes the ids into `config.json`. What changed
  into each version is worked out once, in the background, in a short-lived process of its
  own: right after a start, a big configuration's older versions show *Being worked out*
  for a few seconds.
  This node's identity (`instance_id`) and session key are no settings and never show as a
  difference.
- **Differences:** *What changed* compares a version with the one before it, *Compare with
  live* with what runs now; any two can be picked. Per mapping, CAN bus and settings section
  each setting that differs is shown with its two values (a mapping or bus only one version
  has: the settings in which it differs from a new one's). Lists of objects are matched by
  their id, user name or name (`users[alice].role`, `pools[lab].port`), else by position. A
  password, secret, key, token, hash or webhook URL is never shown, only `********` when it
  is set. A timed capture's end is no setting.
- **A mapping's bootloader** (since 3.9.0): its board settings and its default environment
  ([Bootloader environment](#bootloader-environment)) are part of the mapping here, as on
  its form — saved at once, as every change of them, so each change is a version of its
  own. Its fields are listed under the mapping as `bootloader.type`,
  `bootloader.options.<option>` (`bootloader.options.prompt`,
  `bootloader.options.reset.method`, `bootloader.options.autoboot.key`, …),
  `bootloader.custom.<template>`, `bootloader.credentials` (all its secrets — the stop
  string, the Linux password, the webhooks' URLs and header — as one value, `********` when
  any is set) and `bootloader.default.profile`, `.mode`, `.ram_addr`, `.values.<name>`,
  `.expect.<name>`; a mapping added or deleted lists where its bootloader differs from none.
  A version that changed only a mapping's bootloader shows *Mapping “…”: its bootloader
  changed* and is in that mapping's own history (its form's *Change history*). A board set
  for a mapping that was only live then (added and not saved as default yet) shows under
  that mapping, by its name now. The settings section **Bootloader profiles** (`bootenv`)
  keeps the profiles and the reset queue (admins). A version written before 3.8.0 is read
  with the board settings the 3.8.0 upgrade made of it: from its profiles' settings, and
  U-Boot where the mapping's bootloader had been used. Which had been used: those the
  upgrade's start-up save gave U-Boot with the built-in settings, when the first version
  after it written by 3.8.0 or later is that save (noted as written by ser2netweb itself at
  its start; after a downgrade and another upgrade, that upgrade's), and those whose
  bootloader left a trace (a snapshot, a job, a power-on request) dated before that first
  version — an upgrade that had nothing to save leaves none, so the first change after it
  shows as the change it is; with no version of 3.8.0 or later at all, what the bootloader
  left in the data folder, as 3.8.0 reads it. So the upgrade shows no board as added, and
  a restore from such a version brings those. A kept version written before 3.8.0 notes
  which had been used with its mark when it is kept (`upgrade_used` in `backups/kept.json`),
  so it reads, lists and restores the same once the upgrade's save is pruned or deleted.
- **Restore one mapping or CAN bus:** *Restore as it was* puts it back as the version on the
  left has it. It is an edit like any other: **live** (*Save as default* keeps it after a
  restart), checked as an edit is (ser2netweb's own ports, a serial port another enabled
  mapping uses, MQTT client IDs and topics, a CAN bus's ports; refused, nothing changes),
  applied at once and audited (`mapping_restore`, `can_bus_restore`; the REST API's with
  `api_` in front). A mapping or bus deleted since comes back as new, after its neighbour in
  that version. Whether it runs stays as it is now (start and stop are live, like a capture's
  end); one that comes back runs as that version had it. **Secrets, accounts and tokens are
  never restored this way:** the secret fields (MQTT and TLS key passwords) are taken from
  the current mapping or bus — the live one, else the default (one deleted live only) —
  never from the old version, and only where the version uses the same endpoint (the MQTT
  broker's host, port, user, TLS, hostname check and CA file; the client key; the TLS key
  file): restoring a version that pointed at another broker, or checked it less, leaves the
  password empty rather than sending the current one there. A restored CAN bus never sends
  by itself anything it doesn't send now, judged by what the bus does, not only by its
  settings: listen-only and loopback stay on when they are on now; a periodic frame the
  version has on that the bus doesn't send now exactly so (the same identifier, data and
  interval: one stopped by hand, or another frame under the same id) comes back off — when
  the bus sends nothing of its own now (stopped, listen-only, transmission off), one the
  live settings have on exactly so stays as it is; the rest-bus simulation's start with the
  bus comes back off when the simulation doesn't run now and the restore would start it;
  transmission itself stays off when it is off now. Someone starts them again on its page;
  the page says which before and after the restore (`transmit_off` in the REST answer). One
  restored as new has them empty. The page (before and after the restore) and
  the REST answer (`secrets_missing`: the field, and why: `none`, or `endpoint` with the
  settings that differ) name the fields to fill in. A CAN bus's database files that are no
  longer stored are left out
  (the notice names them). To bring back a whole configuration with its accounts, use
  Settings → *Configuration backups* (admins).
- **Keep a version:** an admin keeps a version for good with **Keep…** on its row, with a
  note of up to 200 characters on one line (optional), and *Keep this version*. A kept
  version is never deleted by the limit of 50 versions or by *Retention*, and counts toward
  neither (so up to 50 others stay besides it, and with *Retention* the newest 5 others);
  Settings → *Configuration backups* doesn't delete it (*Delete all backups* leaves it)
  until it is released with **Stop keeping**; **Edit note…** changes its note. At most 10
  versions are kept: one more is refused until another is released. A note is plain text:
  no line breaks, control or format characters (such as a bidi override or a zero-width
  space). The list marks it *kept* with its note — for every role, viewers too — and
  operators and admins also see who kept it and when. Taking a deleted account out of the
  backups (*Remove it from the backups*, which also offers a name only a kept version's
  *who* still holds) leaves the version kept and takes that account's name out of who kept
  it (the note stays as written); a start or stop right after the newest version was kept
  writes a version of its own instead of updating the kept one. The marks are stored in
  `backups/kept.json` (`{"<backup>": {"note", "by", "time"}}`, next to `authors.json`);
  keeping and releasing are audited (`config_version_keep`, `config_version_release`; the
  REST API's with `api_` in front). A `kept.json` that can't be read (edited by hand and
  broken, its permissions) is never taken for "nothing kept": until it is fixed or removed,
  no backup is pruned or deleted — `backups/` grows with every change until then —,
  keeping, releasing and *Remove it from the backups* are refused, `all.log` has a WARNING
  and the Change history page and Settings → *Configuration backups* tell admins (the REST
  API: `"kept_unreadable": true` in `GET /config/versions`).
  Keeping a version written before 3.8.0 also notes how its upgrade set up the bootloaders
  (see the version before 3.8.0 above); while the upgrade's save can't be read it is refused
  (try again; the REST API: `409` `unreadable`).
  A release before 3.9.0 ignores the marks: it prunes and deletes a kept version as any
  other (*Going back to an older version* in [Configuration & state
  files](#configuration--state-files)).
- **Who sees what:** every role opens the page. Viewers see the versions and which
  settings of the mappings, CAN buses and port pools differ — on the web page without the
  values, as only operators open a mapping's form; a viewer REST token gets the values with
  secrets masked, as its `GET` of a mapping does; operators also the values, who wrote each
  version (the account, how, when) and restore
  mappings; admins see the other settings sections too (accounts, tokens, sign-in, the
  cluster, notifications, updates: their differences, secrets masked; the others get their
  number), the request and address of each author (and the audit records' detail), and
  restore CAN buses, as their edits need an admin. A mapping's bootloader is shown to
  operators and admins (secrets masked); viewers see nothing of it — not its fields, and not
  a mapping as changed (nor a version in its history) when only its bootloader changed.
- **Restore and the bootloader** (since 3.9.0): an **admin's** *Restore as it was* of a
  mapping also puts its board settings and default environment back as the version has
  them (type *none* and no default environment too, when the version had none). That part
  is saved to `config.json` at once, in the same change as the mapping (a failed save
  changes nothing), and audited with it (`mapping_restore`: "…, its bootloader too (…;
  saved)"). Its **secrets are never taken from the version**: the current ones stay, and
  those the version had set that are empty now are named (fill them in at mapping →
  **Edit** → **Bootloader**); a webhook reset whose URLs are not set now comes back as
  *none*. The board settings and the default environment come back **each on its own**:
  board settings this release can't use (a newer release's) stay as they are; the
  default environment is checked as saving it on the form is — its values against its
  profile now, its profile's type against the board the mapping has after the restore —
  and stays as it is when that fails, the notice saying why. A default environment
  naming a profile that no longer exists comes back as it is (a job that uses it says so),
  and the notice names it. An **operator's** restore leaves the bootloader as it is, as
  only admins change it (when an admin's would change nothing, the page says so instead);
  the page says what happens to it before the restore, and what happened after it.
- **REST API** (`change-history` in `features`): `GET /api/v1/config/versions`,
  `GET /api/v1/config/diff?from=<version>&to=<version>`, `POST /api/v1/config/restore`;
  keeping a version (`config-keep`): `PUT` / `DELETE /api/v1/config/versions/<backup>/keep`
  ([REST API](#rest-api)); the bootloader's part: `change-history-bootloader`.

## Content alerts

A mapping can watch its own traffic for a text, a regular expression or hex bytes: the
mapping form's **Content alerts** (up to 20 rules; the REST API's `options.content_rules`).
A match is written to the mapping's log (and `all.log`) and sent as the notification
**Traffic content matched** (`content_match`) with a short excerpt, when that event is ticked
in Settings → *Notifications*. Since 3.6.1 each match is also a `content-match` event in the
line's traffic history, at the time of the traffic it matched (the rule and the direction, no
excerpt: at most 10 per rule in 10 s; see the line events in [Traffic history of serial
and network lines](#traffic-history-of-serial-and-network-lines)). CAN buses have their own alerts ([CAN buses](#can-buses)).

- **A rule:** a name (blank: the notification names it by its pattern), the match type —
  **Text** (the text as it is, letter case counts), **Regular expression** (Python syntax;
  `(?i)` at the start ignores letter case) or **Hex bytes** (`02 FF 10`, `02:ff:10`,
  `0x02 0xFF`, `02ff10`; up to 64 bytes) —, where to look (**What the device sends**, **What
  is sent to the device** — by a client, the web console, MQTT or the poll string — or **Both
  directions**; on a serial-to-serial bridge the device is port A: what port A sends, what
  port B sends), **Notify at most every** so many seconds (1–86400, 60 by default) and an
  **On** box. A text or regular expression has at most 256 characters (a hex pattern at
  most 320).
- **How it matches:** text and regular expressions are matched in the traffic decoded with
  the mapping's *Console text encoding* (bytes it can't decode read as `�`), line by line: a
  CR or an LF ends a line, so `^` and `$` are a line's start and end, and no match spans
  two lines. A line is searched once it is complete: when its line end comes. What the
  device sends is also searched when it gets no new traffic for a second (a prompt without a
  line end, such as `login:`, is found that way); what is sent to the device when it gets
  none for 5 seconds (past a pause in typing, so a typed command is searched on Enter, but a
  command sent without a line end, by MQTT or a poll string, is found too; on a
  serial-to-serial bridge both ports are devices and get the 1-second look). The pauses are
  measured on the monotonic clock: a step of the system clock changes nothing. A typed
  command is best caught with a rule for *What is sent to the device*: the device's echo is
  what the device sends, and a *Both directions* rule may see it at a pause in typing. A
  line is never searched while it is
  still arriving, so `OK$` does not match the `status OK` of `status OK, but degraded` and
  `TEMP=(\d+)` reports `TEMP=123`, not `TEMP=1`. A device's line that pauses for more than a
  second in the middle is searched at the pause: a match that reaches the pause is counted
  then (its excerpt shows the line up to the pause) and not again when the line goes on;
  each occurrence is counted once. A line that grows past 4096 characters is searched in
  parts as it arrives. A regular expression reads at most 1024 characters per search: a
  longer line is searched in windows of 1024 characters, 512 apart, each seeing a few
  characters of the line around it (so `\b` and a lookbehind work at a window's edge), and
  a match of up to 512 characters is found anywhere in it. Hex bytes are matched in the raw
  bytes, each occurrence once. A pattern that arrives split over several reads is found all
  the same. The matching runs in a thread of its own and reads what came at most ten times a
  second; text and hex rules search each batch with the C code of Python's string search (in
  proportion to the traffic, for a pattern of bounded length), so the thread leaves the rest
  of ser2netweb its share of the processor (in the tests, 20 text rules over a 1 MB backlog
  kept the event loop's network round trips within about 1.5 times their usual time). If it
  can't keep up (more than 1 MB waiting for a mapping), the rest is left out, the mapping's
  log says how many bytes were not looked at, and nothing is matched across that gap (the
  lines in progress, both directions, are searched first; so are they when the mapping
  restarts).
- **Regular expressions run in a process of their own:** Python's regular expressions have
  no time limit, and one can take time out of all proportion to the line. So they run in a
  separate process that ser2netweb starts while a mapping has a regular expression rule,
  fed by a thread of its own in pieces, the mappings taking turns: a slow expression on one
  mapping's backlog holds up neither the text and hex rules nor, beyond a piece, the other
  mappings' regular expressions (more than 1 MB waiting for one mapping's regular
  expressions is not searched by them, and its log says how much); a piece already queued
  is searched with the rules the mapping has then (none once it is disabled). Each search
  there (lines of up to 1024 characters together, or 1024 characters of a longer line) may
  take 100 ms of processor time. Lines searched together that take longer are searched again
  one by one; a line (or window) whose own search takes longer is stopped and skipped, the
  rule's other lines are searched, and the mapping's log says so; after three such searches
  in a batch the rest of the batch is not searched for the rule (the log says how much). What
  an earlier look at a line searched already is not searched again. A batch with such a
  search is a strike, but one line gives one strike, however often it is looked at; a rule
  with three strikes within 10 minutes is **switched off**: it is written
  disabled in the mapping (live and in its default in `config.json`, so it stays off after
  a restart), with when and why (`disabled_reason`, shown in the form: *Switched off by
  ser2netweb: …*), the mapping's log says so, and the notification **Content rule switched
  off** (`content_rule_off`; also sent where *Traffic content matched* is ticked) names the
  rule and the reason. On Linux and macOS a processor-time timer stops such a search at
  100 ms, and only that counts: a process held up by a busy or suspended machine is not the
  rule's fault (its batch is tried once more in a new process, then skipped, and the log
  says so). Where no such timer exists (Windows), a search that gives no answer for 5
  seconds ends the process; the rule is tried once more in a new process, and stuck again
  while the process kept the processor busy, that counts as one of the three (a process the
  machine held up is skipped, as above). The other rules of the batch run in a new process,
  waited for as long as it takes to start, and find what is in it. Either way the other
  rules, the data and the web UI go on. The
  process ends by itself when no regular expression rule is left (or ser2netweb stops); a
  standalone build's process runs from the files the program unpacked, without unpacking them
  again.
  Switch the rule on again (tick *On*) once its expression is fixed. When a rule is saved
  (the form, the REST API, a cluster node's edit), each regular expression that is new (or
  changed, or switched on) is first run over test texts of up to 1024 characters (the most
  one search reads; runs of the pattern's own characters too) in a worker of its own: one
  whose search there takes longer than a second, twice, is **refused** (ten times the limit:
  it would be switched off at once), as is one whose test the worker could not finish (held
  up twice) and one that doesn't compile or matches an empty text (it would match every
  line). One that took more than 100 ms there, or more than 25 ms, is warned about (traffic
  like the test text would switch it off, or might on a slower or busier machine). These
  times are this machine's: the same pattern takes several times as long on a Raspberry Pi
  as on a PC. The test of one edit takes at most 5 seconds, and runs before the edit takes
  the configuration's lock, so no other change waits for it; a regular expression it could
  not get to in that time is refused (save fewer new ones at a time). A rule already stored
  is never tested again, so it doesn't hold up an edit of something else; an import or a
  restored backup is not tested either (the strikes at run time switch a slow rule off). The shapes known to take long are **warned about** but taken (the save's notice, the
  REST answer's `warnings`): a repeated
  group with a repeat inside (`(a+)+`, `(\w+\s)*`: write `[\w\s]+`), alternatives inside a
  repeat that can begin alike (`(a|a)*`), two repeats that can take the same characters and
  something after them (`.*a.*b`, `\w+\d+x`: a rule matches anywhere in a line, so a
  leading `.*` is not needed), a back reference (`\1`).
- **How often:** a rule notifies at most once per its interval; the matches in between are
  counted, and the next notification says how many there were (`more_matches`). The content
  notifications have a queue and a limit of their own, 10 a minute for the node, shared
  fairly: the rules that notified in the last 10 minutes share 6 of the 10, each at most its
  part (and 3 a minute), and a rule that didn't (a rare alert, such as a `PANIC` rule) may
  use all 10. A notification the limit holds back waits; its match is written to the
  mapping's log at once. The waiting ones are tried again every tenth of a second or so, the
  rule whose last notification is the oldest first, and go out as soon as there is room,
  with the matches meanwhile counted in them: a rare alert waits at most until the minute's
  first notifications have aged out (longer only when more rare alerts than the limit come
  at once), and a regular rule is not starved by chatty ones. One that could not be queued
  waits the same way. The other events keep their
  own limit, 20 a minute, and *Content rule switched off* goes with them: however many rules
  match, a lost device, a link going down or a rule switched off is neither held up nor left
  out for them.
- **What is sent:** the title *ser2netweb `<node>`: `<mapping>` — traffic content matched*;
  the text names the rule, its type, the direction, the time (with milliseconds) and the
  excerpt — the line around the match (at most 200 characters, `…` where it was cut;
  control characters as `\x1b`), or for hex the matched bytes in brackets with up to 16
  bytes on each side. The
  generic JSON webhook also gets these fields:

  ```json
  {"event": "content_match", "mapping": "PLC-1", "node": "line-3", "detail": "...",
   "mapping_id": "a1b2c3d4e5f6", "rule": "Overheat", "rule_index": 0, "match": "regex",
   "pattern": "TEMP=(\\d+) ALARM", "direction": "from_device",
   "matched_at": "2026-12-12T19:52:07.123+03:00", "excerpt": "TEMP=98 ALARM",
   "excerpt_format": "text", "more_matches": 3}
  ```

  The excerpt is what a device or a client sent, so the chat services get it as plain text:
  Slack with `&`, `<` and `>` escaped, Discord with every Markdown mark escaped and mentions
  switched off, Microsoft Teams in a card element without Markdown; an excerpt can't ping
  anyone, show a link under another text or format itself. Telegram and e-mail get plain
  text anyway.
- **Privacy:** the excerpt is traffic: it goes to the notification services as it is,
  unless Settings → *Notifications* → *Leave out personal data* is on — then
  `content_match` has no excerpt (the rule, the direction, the time and the mapping only;
  the mapping's log keeps it). Make no rule that matches where passwords or other secrets
  are typed (what is sent to a console after `Password:`).
- **Live and default:** the rules are mapping settings, live until saved as default like
  the others ([Live and default settings](#live-and-default-settings)); the rules that run
  are the live ones, read again every second. A rule stored in `config.json` that can't be
  used (written by hand) is
  not used, and the mapping's log says why; the form and the REST API refuse it with the
  reason. A version before 3.6.0 drops the rules when it saves `config.json`; a mapping
  without rules is written as before.

## Bootloader environment

> **Preview (3.6.0).** It works and is tested, and may still change. **Tested:** Debian's
> U-Boot 2019.07, 2021.01, 2023.01, 2024.01 and 2025.01 in QEMU (in CI: read, the three
> write methods, saveenv's success and failure, stops, a damaged stored copy) and a U-Boot
> simulator (hush and the simple parser, saveenv's answers per medium and version, Linux and
> `fw_setenv`, custom profiles, busy boards, swapped adapters). **Not tested yet:** real
> boards and vendor U-Boots (other media, other prompts and answers). **Automatic resets are
> off:** a mapping's reset is *none* until an admin sets one (mapping → **Edit** →
> **Bootloader**). Please report what you see —
> the job's transcript (*Jobs* on the board's bootloader pane; secrets are shown as
> `******`), the board and its U-Boot version — as an
> [issue](https://github.com/haliskilic/ser2netweb/issues). In `GET /api/v1/info` the feature
> `bootloader-env` is also listed under `preview`.

![A mapping console's bootloader pane (Preview): the board's snapshots, two of them compared](screenshots/12-bootloader.png)

A board's **U-Boot environment** (or another bootloader's or device CLI's settings, with a
custom profile) is read, compared and written through its serial console, from the browser
or the REST API. It builds on the [console sequences](#console-commands-and-sequences): every
operation is a job that holds the port alone while it runs, is audited and keeps a
transcript.

**Where:** a mapping whose bootloader an admin set (3.8.0: mapping → **Edit** →
**Bootloader**, below; a mapping set to *none* shows nothing of it anywhere) has, for
operators and admins, a line under its name in the mappings table — its type (**U-Boot** or
**other**) and its status: *same as default* or *differs from default* (its newest snapshot
against its default environment, as *Compare with the default* tells), *not read yet* (no
snapshot), *no default*, *problem* (its default environment can't be used: its profile is
gone, can't be read or is for the other bootloader type), and *not
stored* while a job left the board's RAM environment changed and unsaved — and a
**Bootloader** button, which opens its console with the bootloader pane. Viewers see none of
it. On the console, the **Bootloader…** button opens the same pane with **Read from the
board**, **Compare with the default**, **Return to default environment**, **Apply a
profile…**, **One variable…**, **Several boards…**, **Snapshots** and **Jobs**. On a console
that can't type to the device — a read-only mapping, a Modbus gateway, a serial↔serial
bridge — no job runs, and the pane shows what is stored: **Compare with the default**,
**Snapshots** and **Jobs**.

- **Snapshots** lists what was read from this board — the reads, the backups a write keeps
  and the environment after a write — newest first: **View** one, or **compare** one with
  another of this board's, with **another board's** latest or chosen snapshot (pick the
  board, then *its latest snapshot* or one of its own) or with the mapping's **default
  environment** (when it has one; as *Compare with the default* does for the latest one:
  in merge mode only the default's variables, never the protected ones). Admins also
  **save one as a profile** or delete it.
- **Jobs** lists this board's jobs (or every board's, *Show: every board*: also a deleted
  mapping's, while they are kept): their state, **Details** (the result, as when it ran),
  the **Transcript** and **Stop** for a running one.

**Settings → Bootloader profiles** (operators read, admins edit; viewers don't see it)
keeps the **profiles** — view, add, edit, delete, and **Several boards…** on each to apply it
to many mappings at once — and the **reset queue** with the power-on requests still waiting
and the power-on store's alarm. Up to 3.7 these were on a **Bootloader** page in the top bar,
with the snapshots and the jobs; its address, `/bootenv`, leads to Settings → Bootloader
profiles now.

![Settings → Bootloader profiles: the profiles and the reset queue](screenshots/12-bootloader-profiles.png)

**A mapping's bootloader** (3.8.0; mapping → **Edit** → **Bootloader**, admins only —
operators don't see this part of the form; they can read the settings, without the secret
fields, through the REST API). **Bootloader**: *none* (the default: no job
runs on the mapping, and nothing of the bootloader is shown for it), **U-Boot**, or
**other** (another bootloader or a device's command line, driven by commands of its own).
For U-Boot and other it shows:

- **Default environment:** a profile of the board's type (or *none*; one that can't be read
  is listed with its problem, not offered), the mode a return to it uses (merge or exact),
  the RAM address for method A, the values of the profile's parameters for this board (an
  empty one is not stored: a job takes the parameter's default as the profile has it then,
  and a parameter without a default needs a value) and the identity the board must report
  (its expected `serial#` and `ethaddr`). Another bootloader type drops a default
  environment of the other type when the form is saved (DELETE), unless a profile of the
  new type is chosen.
- **Connection:** the bootloader's prompt (learnt from the board when empty), how long a
  command's answer may take, the autoboot text (a regular expression; the built-in one
  knows U-Boot's usual texts) and how the autoboot is stopped — a key (Space, Enter,
  Ctrl-C) or the **stop string** of `AUTOBOOT_KEYED` (a secret field).
- **Reset:** *none — no job resets the board* (the default), its reset command, a DTR or RTS
  pulse (its length and polarity) or a **webhook** — a switchable power outlet — as one
  request or two (power off, a wait, power on), with the webhooks' URLs and an extra header
  line as secret fields; the wait after a reset.
- **Pacing and line limits** (folded): pauses per character and line, the echo check, the
  console's line limit (256) and word limit (16) for `setenv` lines.
- **Linux login** (folded; method C): the user, the password (a secret field), the shell
  prompt, `sudo`, the `fw_printenv` / `fw_setenv` commands and a folder for temporary
  files.
- **Commands of the other bootloader** (type *other* only): how a variable is set, deleted,
  stored and listed, the regular expression that reads one variable from the list, the
  factory reset, the quoting of values and the device's error texts.

![A mapping's form: its Bootloader part (U-Boot, a default environment, a two-step webhook reset)](screenshots/12-bootloader-form.png)

**Secret fields** are never shown: the form says whether one is **set**, a blank field keeps
it, **Remove the stored value** clears it. These settings are **saved at once** when the
mapping is applied — **Apply** or **Apply and save as default**, of a new mapping too — and
are **no part of the mapping's live and default settings** ([Live and default
settings](#live-and-default-settings)): *Back to default* and a restart keep them. Each
change of them is a version of the [change history](#change-history), shown under the
mapping (since 3.9.0), and an admin's *Restore as it was* of the mapping brings them back
too. When only the Bootloader part changed, only it is saved: the mapping itself is not applied
again, so its clients and a job on the board go on; a refusal is shown at its field, the
form stays open. A mapping's **Copy** gets them (secrets included; they stay on the server)
— not the reset webhook's URLs and header line: a copy's webhook reset is *none* until an
admin gives it its own outlet, so it never switches the original board's power — and its
default environment's profile, mode and RAM address, not its values and identity, which are
the other board's. **Settings → Mappings export / import** (3.9.0) carries them with the
mapping too — never the secret fields — with its default environment and the profile it
names; only an admin's import takes them (*Bootloaders travel with their mappings* in
[Configuration & state files](#configuration--state-files)). When the mapping was saved
but its bootloader settings were refused, a notice says so and the form opens again with
what was typed and the reason at its field; the form counts as unsaved until they are saved. A form opened before these settings were
changed elsewhere (another admin, a tab, the REST API) is refused and says so; saving it
again replaces that change. Settings this version can't read (a hand edit, a field of
another version) open with what can be read: saving replaces them. Setting a mapping to *none* keeps the rest
of its settings (and its default environment) for when it is set back. Jobs run only on a
network mapping that is not read-only and no Modbus gateway, while it runs; on any other the
pane shows the stored data only. The REST API's calls are `GET` / `PUT
/api/v1/mappings/<id>/bootloader` (see the REST section).

**Profiles** are named lists of variables (`name=value`; `name=` deletes it) with
parameters such as `{ipaddr}` or `{serial}` (kinds and checks as a sequence's). `${loadaddr}`
is U-Boot's own variable reference and stays as it is; `{{name}}` is the text `{name}`. A
profile is written by hand, imported from a text (`fw_printenv` output as it is; U-Boot's
`printenv` — recognised by its last line, "Environment size" — and `env export -t` escape a
backslash as `\\`: the latter needs the export format) or saved from a snapshot or a text — then its values mean exactly what they say
(their braces are written `{{…}}`); a text or file applied as it is has no parameters. Its options say how it is written: the method, the RAM address
for method A (default `${loadaddr}`; without one, `${kernel_addr_r}`, `${scriptaddr}`), the
protected variables, saveenv and the check after a reset. **How the board is reached is the
mapping's** (3.8.0, mapping → **Edit** → **Bootloader**, above; up to 3.7 a profile's):
the prompt (learnt when empty), pauses per character and line, the echo
check, the console's line limit (256) and word limit (16) for `setenv` lines, the reset
(**none — the default: no job resets the board**; or, set by an admin, the board's reset
command, a **DTR or RTS pulse** with its polarity and length, or a **webhook** — a
switchable power outlet; *Reset the board first*, `reset: true` and the check after a reset
need one), the autoboot text and how it is stopped (a key,
or the keyed stop string of `AUTOBOOT_KEYED`), and for a board that runs Linux the login and
the `fw_printenv` / `fw_setenv` commands. Every job uses them, whatever profile it applies.
A profile from 3.7 still carries its own in `config.json`, unused (its editor says so; they
are kept for a downgrade). **Secret fields** — the autoboot stop string, the
Linux password, the webhooks' URLs and header line — are kept like the other passwords in
`config.json` (`bootenv.boards.<mapping id>.credentials`), never shown (REDACTED in the pages,
the REST API and the change history; an empty field keeps the stored one). A webhook's
body is no secret field and operators see it: put an outlet's API key in the header line
or the URL. Parameters in a webhook's URL (its path and query only: never its scheme or
host) and body are the **mapping's default environment's values** — an admin's, never an
operator's, who would choose the outlet that is switched — URL-encoded in the URL, as JSON
strings in a JSON body (whose parameters must be inside its strings), URL-encoded in
another body. The job's
transcript shows the stop string and the password as `******`; the traffic history records
the bytes as they were sent.

**Webhook resets in one or two steps, through a queue per PDU.** A webhook reset
(`options.reset.method` `"webhook"`) is either **one request** (`webhook_mode` `"single"`,
the default: a PDU's power-cycle call — *Reset webhook URL*, `webhook_method`,
`webhook_body`) or **two** (`"two_step"`: a power-off request — *Power-off webhook URL*,
`off_method`, `off_body` —, then `off_s` seconds without power (0–300, default 5), then a
power-on request — *Power-on webhook URL*, `on_method`, `on_body`); both steps take the
header line and the parameter rules above; a webhook reset without its URLs is
refused when the mapping's bootloader settings are saved. `off_s` must be longer than any delay the PDU adds by
itself (a "delayed off" or sequencing setting), or the power-on request may come first.

Every request goes through the **reset queue** of its target (scheme, host and port, as
written: one PDU by name and by address, or over http and https, is two targets): one
request at a time per PDU and at least one second after the request before it (its start
and its end), first come first served, so ten boards reset at once never send ten requests
to one PDU together; requests to different PDUs go side by side. An admin sets both in
Settings → Bootloader profiles (*Reset queue*, `PUT /api/v1/bootenv/settings`, kept in
`config.json`'s `bootenv.reset_queue`; not a live setting; a change reaches the requests
already waiting),
and how long a request may wait (default 300 s): one that waits longer fails the reset step
("… waited … in the reset queue … and was not sent"). The job's progress shows its place in
the queue. A two-step reset queues its power-off and power-on requests separately — its
board's wait is outside the queue, so other boards' requests go out meanwhile. Two mappings
whose resets switch the same outlet (the same resolved URLs: one board with two consoles)
never get in each other's way: a job on a mapping whose bootloader settings reset it by
webhook holds that outlet for its **whole run**, so a job on the other
mapping waits until it ended ("another job on a mapping that switches the same outlet is
running") and can't cut the power while the first one writes or saves. (A mapping whose
reset is no webhook holds nothing: give both consoles' mappings the same webhook reset.)

**A board is never left powered off.** Before the power-off request goes out, a record is
written to the data folder (`bootenv/power-on.json`, atomically, off the event loop, in a
folder only ser2netweb's account can read — on Windows too; several resets at once never
lose each other's records, and a reader never waits for a disk write). It
holds the mapping, the profile the job applied and its parameter values, and the power-on
request **pinned** as it was resolved — method, URL, body and the header line (the same
trust as `config.json`'s credentials) —, so the outlet that was switched off is the one
switched on. Each try compares it with what the mapping's bootloader settings resolve to
now: when only the
header line's value differs (a rotated token) the new one is used by itself; any other
difference — another URL, body or method, another header name, or a header that can route
the request elsewhere (`Host`, `Forwarded`, `X-Forwarded-*`), a mapping deleted, set to no
bootloader or no longer resetting in two steps — keeps the pinned request and says so on
the pane and in Settings → Bootloader profiles (the PDU's address
for admins only; the comparison is made again whenever a page is opened, so settings
edited since the last try are seen at once), and an admin may explicitly **use the current
request of the bootloader settings** instead: the dialog shows both requests — the method,
the PDU (scheme, host and port), a fingerprint of the URL (`#…`, the same for the same URL;
a webhook URL's path and query are never shown, as in the settings: keys sit there too, like Home
Assistant's `/api/webhook/<id>`) and the body —, the admin confirms, and the server refuses
(409, "look again", with the record as it is now, so confirming again can succeed) when the
record or the settings changed since the page showed them (`POST
/api/v1/mappings/<id>/bootenv/power-on` with `{"use_current": true, "token": …, "expect": …}`
as an admin's `GET` gave them — the requests and the digest only while a re-target is
offered; audited with both targets). A try of the older request still under way then never
removes the re-targeted record: the new request is sent next, and the admin's answer is its
answer.

The power-on request goes once the board's own power-off request has *ended* — also when
two requests at a time are allowed — whatever happens next: the off failed (a refusal, 4xx,
means the board was most likely not switched off — said so —, but the on goes all the
same), the job was stopped or failed during the wait (then at once, after the queue's gap),
or ser2netweb is stopping. Power-on requests go **ahead** of the others in the queue and
are **never timed out** there. While the reset's job is still in its wait the record is
**its job's**: the pane and Settings → Bootloader profiles say "a two-step reset is in
progress", and an admin
can neither send it again nor cancel it (stopping the job sends it too). A try that fails —
any answer but 2xx, no answer at all, or anything that is not HTTP (a mistyped port that
reaches SSH, a TLS error) — is **retried in the background**, 5 s later, then 10, 20 … up
to every 5 minutes, without end, until it is answered or an admin cancels it; the retry
loop is watched and restarted should it ever end by an error. Each failure is logged, shown
on the mapping's bootloader pane and in Settings → Bootloader profiles, and sent as the
notification
*Board may be powered off* (`board_power_off`: one per PDU, naming its boards; on by
default, and also sent where *Serial device lost* is ticked), where an admin can **send it
again** now or **cancel** it after checking the board's power (`POST` / `DELETE
/api/v1/mappings/<id>/bootenv/power-on`, the cancel needs the `token` shown; both audited
with the admin's name and the outcome). Until then the next job on that mapping (or on its
outlet) sends it first and does nothing else until it is answered — a stop ends the job's
wait, not the request — and once it restored power the job catches the board's boot as
after a reset; the job's refusal says why, whose record it is (another mapping's on the
same outlet, maybe) and how to clear it. A background try waits at most a minute for an
outlet a running job holds (then it is a failed try, retried). The record of a mapping that
was deleted stays (listed in Settings → Bootloader profiles, retried) until an admin
cancels it.

At a **server stop** the power-on requests go first: a reset still in its `off_s` wait ends
it at once and sends its power-on (a shorter time without power beats a board left off),
the kept ones are sent, and no new power-off goes out (a reset about to switch a board off
fails cleanly: "ser2netweb is stopping"). They go on beside the rest of the stop — the jobs
that wait for saveenv's answer get it first (at most 30 s; one that has not answered by
then is cut off with its job, and its board stays marked), then the jobs, the mappings and
the ports stop — and the ones not answered by then get a last wait at the very end: per
PDU about 3 s and the admin's gap each, plus 10 s, at most 110 s. They keep the admin's
gap when they fit that and a shorter one (at least 0.5 s) when they don't. Both waits come
on top of the 20 s the rest of the stop has (5 s of HTTP stop before it), so neither cuts
it short; that is time enough for several dozen boards. The shipped systemd units set
`TimeoutStopSec=180` and `docker-compose.yml` `stop_grace_period: 180s` (`docker run
--stop-timeout 180`), which cover both waits and the traffic history's own 4 s with 11 s to
spare (169 s at most), as do the snap, the OpenRC scripts of the Alpine and Gentoo recipes
(`retry="TERM/180/KILL/5"`) and the Homebrew service (`stop_timeout 180`); Windows waits as
long as the stop reports progress. A service manager that kills the stop sooner (systemd's
default 90 s, Docker's 10 s, OpenRC's 5 s, MacPorts' startup item 20 s, a FreeBSD shutdown's
`rcshutdown_timeout` of 90 s for all services — `service ser2netweb stop` itself waits)
leaves the rest on disk. Whatever is not answered stays on disk and goes first at the
next start, before any job runs on its mapping. A `power-on.json` that can't be **parsed**
is an **alarm**: it is moved aside (`power-on.json.bad-<time>`, never overwritten), logged
and notified; the records that can still be read from it are written back for an admin's
review (send or cancel each, after checking the board — they survive restarts, and one that
was handled does not come back); jobs that can reset a board by webhook are refused until an
admin has checked the boards' power and acknowledged it (Settings → Bootloader profiles,
`DELETE
/api/v1/bootenv/power-on/unreadable`; the bad copy is kept, its header lines blanked) —
also after a restart. One that can't be **read**
(its permissions, an I/O error) is never moved or written over: the alarm says so and it is
read again every 30 s. Every webhook request is in the audit log (`bootenv_reset_request`:
the mapping, the step, the target, the HTTP status and on whose behalf). Command and DTR /
RTS resets don't use the queue; webhook requests never go through an HTTP proxy (the header
and the URL are secrets).

**What an apply does**, in order (each step is shown with the job's progress):
1. **Reach the prompt:** first listen — a board that keeps printing (a boot, a flash write)
   is left alone and nothing is sent — then **Ctrl-U** (what someone left typed at the
   console is dropped, not run) and a **blank line** (an empty command). Never a bare
   Enter, which U-Boot reads as "repeat the last command" (`run`, `sf`, `nand`, `env`,
   `tftpboot` … repeat), except at a login prompt. Ctrl-C only where nothing can be
   running: at a hush continuation prompt (`> `, an open quote someone left; its half line
   is dropped, not run) and after the job's own line was cut off (before a rollback types
   anything). **A board that does not answer is not reset:** it may be running someone's
   command (`sf erase`, `mmc write` poll only for Ctrl-C), so the job stops ("the board
   does not answer"), unless it was asked to reset (`reset: true`), the mapping's
   bootloader settings have a reset, nobody is connected and nobody sent the board anything for 60 seconds — also
   through a session that has ended, or before the mapping was restarted — and then it says
   so before it resets. A board whose prompt answers but runs
   Linux while method A or B was chosen is reset as its bootloader settings say (a read only when asked
   to; an apply unless someone else uses the board or sent it something in the last 60
   seconds, or `reset` is false); then the autoboot text is caught, the stop key or string
   sent, and the boot text read: "bad CRC, using default environment" means the stored
   environment was not loaded — no job saves over it (the mapping is marked) unless an
   admin forces it; restore a snapshot.
2. **Probe:** `version`, `help` (env import, env default, loady, loadx, crc32, saveenv),
   the parser (hush or the simple one), the environment's size and limit, `bdinfo` (DRAM,
   relocaddr, the stack).
3. **Backup:** `printenv -a` (variables whose name starts with "." too — `.flags`,
   `.callbacks`; plain `printenv` where -a is missing, with a warning), kept as a
   **snapshot** with the board's identity (serial#, ethaddr, board, version); restoring it
   is an exact apply of that snapshot. Such hidden variables are never written or deleted
   (an exact apply leaves them, a factory reset deletes them: they are in the backup). U-Boot
   prints its environment escaped (a backslash as `\\`, a line break as a backslash at the
   end of the line) and ends it with "Environment size": both are read so, and a printenv
   without that line (cut short) stops the job before anything is written.
4. **Checks**, before anything is written: the environment's size after the apply, the
   board's identity (an expected `serial#`), protected and write-once variables, the RAM
   address inside DRAM and below U-Boot's own memory (method A only with a known DRAM or an
   admin's literal address), values a `setenv` line can carry (a single quote, blanks in a
   row for the simple parser, line length), every protected value that has to be written
   back (a factory reset clears them all, `ethaddr` and `serial#` included), `baudrate`
   (changing it loses the console: force only), and on Linux a `fw_printenv` that shows its
   default environment ("bad CRC": refused unless forced). A failed check writes nothing.
5. **Write**, by the method chosen automatically or fixed: **A** — `loady` (YMODEM; `loadx`
   = XMODEM when it is missing) of the text to the RAM address, `crc32` compared with ours,
   `env import -t` with the true size; **B** — `setenv` a line each, escaped for the parser,
   paced and always echo-checked; **C** — the board runs Linux and its autoboot is not
   stopped: the script goes over the console base64-encoded in a here-document (no value
   byte reaches the shell), its `cksum` is checked, then `fw_setenv -s`; the temporary file
   is removed and the login this job made is closed. Auto takes A when the board has `env import`, loady and a safe RAM
   address, else B; a board found in Linux takes C.
6. **Read it all back** and compare with what was meant — every variable, not only the
   profile's: a difference stops here, before `saveenv`.
7. **`saveenv`**: on hush it is sent as `saveenv && echo s2n-saved-<nonce>` and counts as
   stored only when the nonce comes back — saveenv's own return code (every failed save
   returns failure, also those that print nothing). Its answer is read too, as U-Boot's
   sources print it for each medium and version (2018.03 and later end with OK or
   `Failed (n)`; older ones with the medium's own lines — NOR flash's "Protected 1
   sectors", a redundant SPI flash's "Valid environment: 2"; "No MMC card found", "** Bad
   device" are failures — also when the nonce came back; a NAND's "Skipping bad block" is
   not). On the simple parser (no `&&`) the answer alone decides, and one that is neither a
   known success nor a failure means the stored environment is **unknown** (never
   "stored") — so is nothing at all after "Saving Environment to …" (an EEPROM, NVRAM or
   DataFlash prints nothing on failure either). A failure is tried once more after another
   read-back of the whole environment (every variable as intended, not only the profile's)
   — not when saveenv's answer says U-Boot fell back to its default environment (a failed
   SPI flash probe: then never save, reset), nor when the RAM environment changed.
   A board without stored environment shows "applied, not persistent". Optionally **reset
   and check again** (the stored copy read back after a reset; when U-Boot then says "bad
   CRC", the stored copy is damaged). A stop while saveenv runs does not cut it off: its
   answer is waited for; a stop while its line is still being typed clears the line
   (Ctrl-U) and rolls back — saveenv never ran, nothing is waited for. While a job waits for
   it, the mapping is not restarted, a server stop waits (at most 30 seconds, before it
   stops the jobs; its own 20-second limit grows by that wait) and an update waits for
   every running bootloader job (closing the port drops DTR and RTS, which reset a board
   wired for it).

**Nothing is stored before `saveenv`, and a failure is rolled back:** before a job first
changes the board's RAM environment, the board on that mapping is marked on disk as having
**unsaved changes** (shown on the console's pane; the mark holds the board's serial# and
ethaddr, so a board that moved to another port — USB adapters that came back in another
order — is still known, and a different board on the marked mapping is not held back); the
mark goes when `saveenv` stored them or the job rolled them back. A mark file that can't be
read counts as a mark. When a job fails or is stopped after its first change, the board is
reset (when the mapping's bootloader settings have a way to and the job may) or what changed is put back from the
backup (a variable is deleted only when the backup proves it was not there), and checked.
When that can't be done — or ser2netweb stops, crashes or loses power in the middle — the
mark stays, also across a restart: no job runs `saveenv` there — it would store those
changes too — until a job reset the board (*Reset the board first*, `"reset_first":
true`), the board was found running Linux, or an admin clears the mark after resetting it.
Only evidence about **the same board** clears a mark: its serial# or ethaddr (or, for a
board that has neither, its mapping). A reset, a rollback or a Linux read of another board
— on the marked mapping or elsewhere — leaves it.

When `saveenv` was sent and did not report success (a flash error, a timeout, a stop, an
answer that proves nothing), the stored environment is **unknown** and the board's RAM
holds the only copy known to be right. The job, every later job on that board and every
refusal say so: **do not reset or power off the board — run a pull, or retry `saveenv`**
(apply again: the read-back is checked first; or `saveenv` at the console). Until it is
stored, no job resets that board — not a reset first, not one asked for, not a rollback's —
unless someone acknowledges the loss: *A reset may lose what saveenv left unstored in RAM*,
`"ack_unsaved": true`. Storing it (any job's saveenv that succeeds) clears the mark; so
does an admin's. A power cut *during* `saveenv` on a board with a single environment copy
makes U-Boot start with its default environment ("bad CRC"): restore the backup snapshot;
redundant environments are safe.

**A new board** whose environment was never saved starts with "bad CRC, using default
environment" — the same text as a damaged copy, so a job stops there. An admin who knows it
is a new board ticks *New board* (`"new_board": true`): the job then stores the profile over
U-Boot's default environment (a warning says so).

**What reaches the board:** variable names are letters, digits and `_ . : / + @ % , # -`
(not starting with `-` or `#`, which `setenv` reads as a flag and `env import` as a
comment) and quoted on every command line; a single variable is read from the whole
`printenv`, never named in a command; values never hold a control character (Ctrl-C, Esc,
a line break); a value with a backslash or a single quote is written by method A (env
import) only — U-Boot's parsers read a backslash even inside single quotes; another
bootloader's quoting (its commands in the mapping's bootloader settings) is for the command
line those commands drive — `single` (no single quote
or backslash), `double` (`\ " $` and backticks escaped, no `!`), `backslash`, `none` (plain
values only) — and its values never start with `-` (an option to the template's command);
a `none` value has no word starting with `-` either; the reset command is a fixed command
without parameters; a reset webhook's redirect is not
followed.

**Modes:** **merge** (only the listed variables change), **exact** (the others are deleted,
except the protected ones and what U-Boot sets while it runs — `ver`, `stdout`, `filesize`,
`baudrate` …), **factory** (`env default -a`, then the profile on top). **Protected
variables** — `ethaddr`, `eth*addr`, `serial#` and the profile's own — are read before and
written back after every mode, factory included; a profile value for one the board already
has is not written (a warning says so) unless an admin **forces** the job, which also makes
the factory reset `env default -f -a`. A board without the variable gets it (a new board's
MAC address from `{mac}`).

**A mapping's default environment:** an admin assigns a mapping a profile of its
bootloader's type, that board's parameter values, the mode it returns to it with (merge, or
exact), the RAM address and the expected `serial#` and `ethaddr` (mapping → **Edit** →
**Bootloader**). **Return to default environment** applies it; operators may run it in the
mode the admin chose. *Compare with the default* shows how the board's last snapshot
differs from it, and the mappings table shows the outcome as the row's status.

**Several boards:** one profile (or each board's default environment) on many mappings at
once; the values per board from a table or a CSV whose rows are keyed by **mapping** (id or
name) or by the board's **serial#** — then each board takes the row of the serial# it
reports, and one without a row stops before writing; every board reads its serial# before
any of them writes (at most 10 minutes; a board whose job ended before it began is not
waited for), and two boards that report the same one both stop (cloned environments).

**Who may do what:**

| | viewer | operator | admin |
|---|---|---|---|
| See profiles (no secret fields) and snapshots | – | yes | yes |
| Read a board, compare | – | yes | yes |
| Apply a saved profile in merge mode, one variable, the default environment | – | yes | yes |
| Exact or factory mode, force, a RAM address, an environment that is no saved profile | – | – | yes |
| Profiles, default environments, deleting snapshots | – | – | yes |
| Read a mapping's bootloader settings (no secret fields; the REST API) | – | yes | yes |
| A mapping's bootloader settings (type, reset, autoboot, login, secret fields) | – | – | yes |

A REST API token with the scope **Bootloader: apply** (Settings → API tokens, made by an
admin) reaches only these calls and applies there as an admin does, in every mode — for
provisioning scripts; it doesn't edit profiles, defaults or a mapping's bootloader
settings. An operator's `expect` adds to the identity an admin gave a default environment,
never replaces it. Every job uses the mapping's own bootloader settings (its reset, webhook
and login), whoever runs it and whatever profile it applies.

**Stored:** the profiles, the default environments and (3.8.0) the mappings' bootloader
settings (`boards`) in `config.json`'s `bootenv` section
(written at once, not a live setting; a release before 3.6.0 drops it at its first save),
the snapshots under the data folder's `bootenv/<mapping>/` (the last 100 per mapping), the
jobs with the console's (`jobs/`). Audit records: `bootenv_job` / `bootenv_job_end` for
every job, `bootenv_profile_add` / `_update` / `_delete`, `bootenv_default_set` /
`_clear`, `bootenv_board_set`, `bootenv_board_migrated`, `bootenv_snapshot_delete`,
`bootenv_bulk` (`api_` from the REST API).

**Upgrading to 3.8.0:** the first start of 3.8.0 (on a `config.json` an older release wrote)
gives each mapping its bootloader settings once, and saves them (with a backup, as every
save): a mapping with a default environment gets the connection settings of that profile —
its reset, autoboot, prompt, pacing, Linux login and secret fields — and its type; one
without, whose bootloader was used before (snapshots, a mark, a power-on request or a
bootloader job in the data folder), gets U-Boot with the built-in settings, as its reads
had; every other mapping gets *none* and shows nothing of the bootloader. The start-up log
names each mapping that got settings (and from which profile), the audit log has one
`bootenv_board_migrated` record with the counts. Check them at mapping → **Edit** →
**Bootloader**: a profile that several mappings shared gave each of them a copy. The
profiles keep their old connection settings in `config.json`, unused. **Going back to
3.7.2** keeps working, but loses what was set in 3.8.0: 3.7.2 runs from the profiles'
connection settings as before (a change of a mapping's bootloader settings made in 3.8.0
is not there) and drops the mappings' settings at its first save — the next start of 3.8.0
makes them again from the profiles. A default environment removed in 3.8.0 is gone in 3.7.2
too.

**Tested against** a U-Boot simulator for the odd cases (no env import, the simple parser,
no crc32, no saveenv, write-once variables, keyed autoboot, overflow, lost characters) and,
in CI, Debian's U-Boot builds 2019.07, 2021.01, 2023.01, 2024.01 and 2025.01 for QEMU's
32- and 64-bit Arm machines (`.github/workflows/bootenv-qemu.yml`).

## CAN buses

A USB-CAN adapter on the computer that runs ser2netweb (on Linux a Kvaser Leaf v3 or any
other SocketCAN adapter; on Windows a Kvaser through CANlib, or another adapter python-can
knows) can be shared over the network as a **CAN bus**: **CAN** in the top bar. Each bus has
a page with a live trace, its identifiers with their periods, sending (single and periodic
frames, transmit and settings locks), live bit-timing changes, its clients, a diagnosis in
plain words with this computer's CAN health report, a bit-timing calculator, driver test
tools, DBC signals with a rest-bus simulation, alerts and MQTT / Sparkplug B, recordings
(captures started by a frame, an error, a bus state, a signal or a serial console's text,
with the seconds before it; the recent frames as a log file; a continuous trace), replaying
a log file into the bus, a timeline of CAN buses and serial consoles together with
cross triggers, its traffic history and its log (the **Log** tab, 3.8.0). Nothing runs
until an admin adds a bus; sending and the network services are off until switched on. The
form asks plainly whether the adapter **only listens** (it never acknowledges a frame) or
**takes part in the bus**: on a bench with one target, that decides whether the target's
frames are acknowledged at all. A bus's changes (its form, start and stop, the adapter
settings set on its page) are live like a mapping's until saved as default
([Live and default settings](#live-and-default-settings)).

Like every mapping, every bus keeps a **traffic history** (100 MB by default): every frame
it carried, every frame a session sent with its result (sent, refused, expired, failed), who
used the bus (sessions with their user, address, frames in and out) and what happened to it
(bus state and bus-off, bit timing set, locks, leases, replays and other jobs, live changes,
start and stop, each with who did it); frames it could not keep are counted as gaps, never
dropped silently. A time range or one session of it can be **replayed to the bus**, as an
operator, through the same replay, transmit policy and locks as a recording
(*Replay from the history…* on the Replay tab): [`docs/CAN.md`](CAN.md#traffic-history).

From developer PCs, in **shared mode** (many people at once, with roles, locks and the audit
log): the browser; the client **`ser2netweb-can`**, a command (a candump-like `dump`, a
cansend-like `send`, `pcap` for `| wireshark -k -i -`, the bit rate, locks), a python-can
interface (`can.Bus(interface="ser2netweb", ...)`: Zephyr's twister and
`west flash --runner canopen`, pytest, canopen, udsoncan) and bridges to a local `vcan`
(Linux: can-utils, Wireshark, ISO-TP) or a Kvaser virtual channel (Windows: CanKing); and
socketcand, SLCAN, cannelloni and pcapng services for existing tools. In **exclusive mode**
(experimental, Linux server) an operator lends the USB adapter itself to one PC for a while
over USB/IP (Linux `usbip`, Windows usbip-win2), and the vendor's tools there use it as if it
were plugged in.

The client is a separate package under the **MIT licence**,
[`clients/ser2netweb-can`](../clients/ser2netweb-can/README.md) (Python 3.9+, needs only
`websockets`; from PyPI: `pip install "ser2netweb-can[python-can]"`, from a checkout:
`pip install "./clients/ser2netweb-can[python-can]"`), so
that any test software may import it. A Leaf v3 needs Linux 6.9 or later; changing a
SocketCAN interface's bit rate needs the optional root helper `ser2netweb-helper.service`
(or systemd-networkd). The requirements, the set-up, the two modes with what each can and
can't do, the client recipes, lending step by step and troubleshooting:
**[`docs/CAN.md`](CAN.md)**. Two Kvaser Leaf v3, one on Linux and one on Windows, were
checked on one bus: classic CAN from 10 kbit/s to 1 Mbit/s and CAN FD up to
1 Mbit/s / 8 Mbit/s ([what they showed](CAN.md#the-kvaser-leaf-v3-in-practice)).

---

## Traffic history

Every mapping and CAN bus (each **line**) keeps a **traffic history**: who connected, when and
from where, what was sent to the device and what came back, and what happened on the line
(the port opened or failed, a setting changed and by whom, a client refused or kicked, a live
change, a start or stop), kept back in time in a circular store of a size per line: when a
line's history is full, its oldest records go first. It is on for every line, the existing
ones too after the upgrade (100 MB each by default), and it runs next to the trace files,
timed captures and CAN recordings, which stay as they are.

- **What it records:** each **session** (one party talking on the line: a TCP client, a
  telnet / RFC 2217 / TLS client, a web console, a REST API send, a Modbus TCP master, a
  connect-out link, an MQTT / Sparkplug write, a cluster node, a CAN client) with its kind,
  address, user or token name, role, TLS client certificate and whether it may write, and
  when it ended, why and how much it moved; the **data** with ns time stamps and its
  direction (to the device with the session that sent it, from the device to every client
  or, as the Modbus gateway's replies, to one); every **CAN frame** received, and each one
  sent with its session and result; **line events**; **gaps** (traffic that could not be
  recorded, and why) and steps of the system clock (on Linux also one made while
  ser2netweb was stopped, found at the next start within the same boot). Session numbers
  go on across restarts; session #0 is the device side.
- **On disk:** `data/history/<line>/` (`m-<mapping id>`, `c-<bus id>`): segments of 4 MB of
  independently compressed blocks with a time index, and `manifest.json`. Writing never holds
  up the traffic: it is queued, and what does not fit (a disk far too slow) becomes a gap
  record. The history keeps a free-space floor of its own above the data disk's shared one
  (where traces and CAN recordings pause): the shared floor plus 2 % of the disk (at least
  64 MB, at most 288 MB, never more than an eighth of the disk), so traces, CAN recordings
  and the archive destinations' files keep their room once the histories have filled the
  disk. Below it the oldest segments of all lines are deleted first to make room, a line's
  newest one kept (also that of a line deleted live, until the deletion is saved); all.log
  says the first deletion and then at most one line a minute. A disk another program filled
  is handled the same way: the history deletes its own oldest segments rather than write
  into the shared floor, and a line pauses (a gap record says how much is missing) only when
  nothing of the history is left to delete.
- **Hash chain:** each segment carries a SHA-256 chain value over the one before it, and
  every hour each line's chain head goes into `data/history/anchors.log`, whose lines are a
  hash chain of their own; the audit log keeps the hash of its newest line
  (`history_anchors`). A check
  (**Verify** on the History tab, daily by itself, `GET /api/v1/history/<line>/verify`,
  `ser2netweb history verify`) finds a segment changed, put in or removed, also in the
  middle and also the newest ones: the tab shows **verified** or **broken at segment N**
  (notification *history_broken*). It does not protect against someone who can rewrite the
  data folder and the audit log alike (root).
- **A deleted mapping or bus** keeps its history (it is listed under *Settings → Traffic
  history → Deleted lines* with its name of the time) until an admin deletes it there.

### The History tab

**History** on a mapping's row in the dashboard (the panel's **Traffic history** tab, next
to the mapping's **Log** and **Trace files**; *Open on a page of its own* gives
`/history/<line>`, whose **← All history** goes back to every line's history) and the
**History** tab of a CAN bus's page (its log is the page's **Log** tab):

![A Modbus gateway's History tab: its events with the Modbus fields decoded, and the replay as a virtual device](screenshots/08-history.png)

- **The header:** size used of its limit, coverage ("last 2 d 6 h": from its oldest to its
  newest record), the hash chain's state with **Verify**, whether it records (or why not), and
  **Download**. When the size covers less than an hour at the rate written so far (a busy
  CAN bus), a hint says how long it covers, with the size form for admins.
- **Sessions:** number, kind, who (account or token), address, opened, closed, duration, bytes
  (frames) in and out, close reason. A click shows that session's events. Next to a user's
  name, in the sessions and in the events, is how it acted: *[local account]*, *[LDAP]*,
  *[Single sign-on (OIDC)]*, *[no sign-in]*, *[API token]* or *[cluster node, via hub]* (a
  call another node passed on): an account whose name only reads like another (`ali (via hub)`,
  a token's name) is told apart.
- **Events:** time in ms (this browser's time zone, or UTC), session, direction (▶ to the
  device, ◀ from it; A → B / B → A for a serial↔serial bridge), length and content as hex,
  text (in the mapping's console encoding) or both. Session openings, line events and gaps
  stand out. Filters: a time range, *Jump to* a time, a session, a direction, the kind of
  event (traffic, sessions, line events and gaps), a text or hex search in the traffic, a CAN
  id with a mask. Pages of 500 (**Newest**, **Older**, **Newer**); **Follow** shows new events
  as they come, a second after they were written at most (on a line that brings more than a
  page between two looks, it jumps to the newest events and says about how many it left
  out). A page reads for at most 3 seconds: *Search on* goes further. A newer page of yours
  on the same line ends your older one that still runs. Text that could start a line or turn
  it around (control characters, line separators, bidi controls) shows as `·`.
- **Modbus:** a Modbus gateway's frames are shown decoded under their bytes (unit, function,
  address, count, values, an exception and its name, a wrong CRC, the transaction of a
  Modbus/TCP frame) with each request paired with its response and the response time; for
  another mapping that carries Modbus RTU, tick **Decode Modbus**. Display only: the history
  keeps the bytes as they are.
- **Admins** also find the line's size (the default, a size of its own, or off) and **Delete
  this history** on the tab.
- **Replay:** with the replay of the history there (a mapping: *Replay as a virtual device*;
  a CAN bus: *Replay from the traffic history*, operators), each session row has **Replay…**
  and the Events view **Replay this range…** (the events shown), which fill the replay in.

### Downloads

**Download** takes the Events view's time range and filters (gzip optional):

| Format | For |
|---|---|
| Text (`.log`) | the trace format with ms, the UTC offset, the session and its address: `2026-12-12 19:52:07.123+03:00 #3 10.0.0.5:51234 net>ser [8] 01 03 ...`; sessions, line events and gaps on lines of their own, Modbus decoded after ` \| ` |
| CSV | a row per event: UTC time, epoch ns, record, type, session, its kind, user and address, direction, length, CAN id (as candump writes it: `123`, `18FF50E5x`) and its flags (FD, BRS, ESI, RTR, ERR), hex, text, details. UTF-8 with a BOM, so a spreadsheet reads it as UTF-8. A text cell that begins with `=`, `+`, `-`, `@` (also their full-width forms), a tab or a CR, also after blanks or zero-width characters, gets a `'` in front, so that no spreadsheet runs a device's or a client's bytes as a formula; the hex column keeps the exact bytes |
| JSON Lines | every field, one object a line (scripts, a SIEM); line separators, bidi and other control characters written as `\uXXXX`, as in the text format, so that every record is one line |
| pcapng | Wireshark: one interface for the line, a packet per data record with its direction and ns time stamp, the session and the line's events in packet comments; a CAN bus as SocketCAN frames, a mapping's bytes as raw payload (`LINKTYPE_USER0`) |
| candump, ASC, TRC, BLF | a CAN bus's frames for can-utils, Vector and PEAK tools (sessions and events as comments where the format has them; BLF needs python-can). A BLF file is made whole on the data disk before its first byte goes out: at most 500 000 records (take candump or ASC for more), and not when the disk is almost full |
| Raw archive (`.zip`) | the segments and `manifest.json` as stored: `ser2netweb history verify <zip>` checks it offline, `ser2netweb history export <zip>` converts it |
| Sessions (CSV, JSON) | the session list only, without the traffic, in the order the sessions ended (those still open last) |

Every download is recorded in the audit log (`history_export`, `api_history_export`: who, the
line, the format, the range, the filters). A download that can't be read to its end (a block
that is damaged, a segment the limit deleted meanwhile) breaks off: the browser or client
reports an incomplete download, never a whole one, and all.log says `broken off`;
`ser2netweb history export` exits with 2 and deletes the file it had begun.

Reading the history never holds up the bridges: pages, chain checks and downloads run in
threads of their own, at most 2 reads (pages, chain checks) and 2 downloads per user at a
time and 8 and 4 for everybody, one of those 4 kept for operators and admins; a viewer's
session-list downloads have places of their own (1 per viewer, 2 for all viewers), so they
never hold an operator's; all the calls of one History: read token together have at
most 4 reads and 2 downloads. A download holds its place until the client has it all: one
whose client takes less than 1 KB/s for a minute is broken off (the web server itself cuts
a client off that takes nothing for about 10 seconds: over a very slow link take a narrower
range or gzip). A call over the limits waits up to 3 seconds and then answers `429`; the
History tab then says so and stays as it is (it asks before it downloads), as it does for a
download refused for another reason. An events page holds and answers about 8 MB at most
(then it ends early, with `next`). Reading never cuts the block a line is collecting short (a client that polls must
not make the history cover less time); a download writes it first at most once in 5
seconds per line, so a file reaches to the last few seconds.

All the history's heavy work shares one CPU budget (since 3.6.1): pages, searches,
downloads, chain checks, archive files, other nodes' calls and replays. Where Python has
its global lock (the GIL, every usual build) one of them works at a time. Every call
running gets an equal share of its time (four downloads four shares, one replay one), no
kind of work is starved, and each gives way while the event loop that runs the bridges and
the web UI is late. An archive file for a destination whose line is about to drop records it
has not got (the state behind `archive_behind`) goes before all of them: losing records
weighs more than a fast download. In the tests, a combined load of exports, searches,
archive rounds, cluster reads and
a replay next to 12 recording lines kept `/healthz` at about 60 ms (median) instead of
0.3–0.4 s, and the bridges kept up. Bulk work still shares the processor with the bridges: on a
small board, large downloads take longer while the lines are busy.

### Who sees what

| | viewer | operator | admin |
|---|---|---|---|
| Sessions, line events, size, coverage, chain state | yes | yes | yes |
| The traffic itself (bytes, frames, Modbus fields) and searching it | – | yes | yes |
| Downloading the session list | yes | yes | yes |
| Downloading with the traffic (every other format, the raw archive) | – | yes | yes |
| Sizes, the default, on / off | – | – | yes |
| Deleting a line's history, or a deleted line's | – | – | yes |

A viewer's Events view shows how much went which way, never what. API tokens follow their
role (viewer, operator); **no token changes sizes or deletes** (an admin's token neither: an
admin does it in the web UI). A token with the scope **History: read** (*Settings → REST API
token → More tokens*) reads every line's history, its traffic and downloads included, and
nothing else (also `GET /api/v1/info`): for a collector or a SIEM.

### Sizes and settings

*Settings → Traffic history* (admins): the size every line keeps (`history.default_mb`, 1 to
100000 MB, 100 by default), each line's own size or *off* (what it has stays readable), the
deleted lines' histories, and the disk: what the histories take, what their sizes add up to,
and a warning when that is more than the disk has room for (above the history's own floor,
[On disk](#traffic-history)). A line's setting is also on its
History tab. Sizes are not in the mapping form or the mapping REST calls: an operator who
changes a mapping can't turn its history off or make it smaller. Every change is written to
`config.json` at once (not a live change), recorded in the line's history and in the audit
log (`history_default`, `history_line`, `history_clear`, `history_delete`); lowering a size
deletes the oldest records at once.

![Settings → Traffic history: the default size, each line's size, what the histories take against the disk](screenshots/09-settings-history.png)

How long 100 MB lasts (measured; data that compresses lasts longer):

| Traffic on the line | On disk | 100 MB keeps about |
|---|---|---|
| A GPS receiver: 2 NMEA sentences a second | 30 B/s | 5 weeks |
| Modbus RTU: 10 polls a second | 170 B/s | 7 days |
| CAN: 1000 frames a second (about 35 % of 500 kbit/s) | 3.5 KB/s | 8 hours |
| 115200 baud, half loaded both ways, data that does not compress | 12 KB/s | 2 hours |
| A line nobody uses | sessions and events only | months |

After the upgrade an admin sees a notice once on the dashboard: history recording is on, and
how much its sizes reserve on this node's disk, with a link to *Settings → Traffic history*.

### REST API and the command line

`/api/v1/history` (API 1.10.0, feature `traffic-history`): the lines; `.../<line>/sessions`,
`.../events` (the filters `from`, `to`, `session`, `dir`, `type`, `q`, `qhex`, `can_id`,
`can_mask`, `cursor`, `limit`, `order`, and `text=1`, `modbus=1`), `.../export?format=...`,
`.../verify`. Times are RFC 3339 or epoch ns. Details: [REST API](#rest-api) and
`openapi.json`.

```bash
# the last hour of a mapping's traffic as text, Modbus decoded
curl -H "Authorization: Bearer $TOKEN" -o plc.log \
  "http://HOST:8080/api/v1/history/m-<mapping id>/export?format=text&modbus=1&from=2026-12-12T18:00:00Z"
# check a downloaded raw archive offline, and turn it into a pcapng for Wireshark
ser2netweb history verify plc.zip
ser2netweb history export plc.zip --format pcapng -o plc.pcapng
```

`ser2netweb history verify <folder | data/history | zip> [--anchor TEXT] [--json]` checks one
line, every line or an archive (with `--anchor`, against a chain head from the audit log;
`--json` prints the result as JSON; exit status 0 intact, 1 broken, 2 unreadable);
`ser2netweb history export <folder | zip> --format FMT [--from --to --session --dir --type
--text --hex --can-id --can-mask --modbus --content hex|text|both --encoding ENC --utc --gzip
-o FILE]` writes any download format (`--content` and `--encoding`: the bytes of the text
format as hex, text or both, and the text's encoding, as a mapping's console has it).

### Archive destinations

*Settings → Traffic history → Archive destinations…* (admins) sends each line's history to
folders and servers elsewhere, file after file, so that it is kept longer than the line's
circular store keeps it, and off this node. Each destination:

![Archive destinations: a folder that has had its first upload and an SFTP server waiting for its schedule](screenshots/11-archive.png)

| Kind | Where | Notes |
|---|---|---|
| Folder | a folder of this computer: a disk, a mounted SMB or NFS share; on Windows also a UNC path (`\\server\share\folder`) | the account ser2netweb runs as must be able to write there. Files are `0640`, never outside the folder: no folder is made through a symbolic link (or a Windows junction), and a planted link or second hard link at a temporary name is refused. On Windows only a drive's path (`D:\archive`) goes without **Authenticate as the service account**; a UNC path (also `\\?\UNC\…`) needs it ticked: Windows signs in to that server with this computer's own account, so point it only at a server of your own. A path without a drive or a server (`\archive`, `/archive`) is no full path, on every Python |
| SFTP | a server over SSH; a password or a private key (OpenSSH, also with a passphrase, or PEM) | the **host key is pinned**: *Test connection* shows the server's fingerprint, an admin compares it with the server's own (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`) and confirms it; nothing is sent before, and a server that shows another key later is refused (and says so) until its new key is confirmed in the destination's form, with the password and keys typed again (a stored secret goes only to the server it was confirmed for). No SSH agent, no `~/.ssh/config`, no Kerberos. Runs in a thread of its own, off the event loop. Needs `asyncssh` and `bcrypt` (`pip install "ser2netweb[sftp]"`; the executables, the image and the package repositories' `.deb`/`.rpm` have both; Homebrew includes `asyncssh` without `bcrypt`, so passwords, unencrypted OpenSSH keys and PEM/PKCS#8 keys work there; loaded only once an SFTP destination is used) |
| FTPS | FTP with explicit TLS (`AUTH TLS`), the data channel protected too; implicit FTPS (port 990) is not supported | the certificate is checked against the system's CAs, or a CA file of this computer (a private CA) |
| FTP | plain FTP | only with **I trust this network**: the password and the files cross the network in clear |
| SMB | a Windows or Samba share (`share/folder`) with a user name and a password (never this computer's own sign-in) | SMB 3 encryption required unless *I trust this network* is ticked. DFS referrals are not followed: name the server and share that hold the folder. Needs `smbprotocol` (`pip install "ser2netweb[smb]"`; the executables, the image, `.deb`/`.rpm` and Homebrew include it). Tested so far against a simulated server only: reports from real Windows and Samba servers are welcome |
| WebDAV | an `https://` folder (Nextcloud, ownCloud, a NAS) | basic authentication over TLS; MKCOL, PUT, MOVE without overwriting |
| S3-compatible | AWS S3, MinIO, Ceph, Wasabi, Backblaze B2, Cloudflare R2 … : endpoint, region, bucket, key prefix, access key and secret key | requests signed with AWS Signature Version 4; path-style or virtual-hosted addressing. Every PUT is conditional (`If-None-Match: *`), so an object is never replaced, also with a key that may only write (`s3:PutObject`; its `HEAD` answers 403, which counts as "not there"), and carries its SHA-256 (`x-amz-meta-sha256`): a PUT sent again after its answer was lost finds its own object. With a key that may only write that can't be told, so the file goes again under another name (a duplicate, never a gap). A store that ignores the header (an old Ceph or MinIO) replaces an object of the same name: give such a key `s3:GetObject` too, so a name taken is seen. Each file goes in a single PUT (no multipart upload): the store's limit for one PUT (5 GB on AWS S3) is the largest file |

A kind whose package is missing is listed as unavailable, with the command that installs it.

**Which folders a folder destination may use** (since 3.6.1): by default any folder the
account can write. Whoever runs the machine can narrow that to a list of folders (and what
is inside them), in `config.json` or in the environment, never from the web UI or the REST
API, so an admin of the web UI can't point the archive at the system's own folders:

```json
"history": {"archive": {"allowed_folders": ["/mnt/archive", "/srv/s2n"], "destinations": []}}
```

or `SER2NETWEB_ARCHIVE_FOLDERS=/mnt/archive:/srv/s2n` (on Windows separated by `;`:
`D:\archive;\\nas\share\s2n`), which wins over `config.json` when it is set and not
empty. A folder is compared with the list once both are resolved: symbolic links and Windows
junctions followed, `..` taken out, on Windows without the letter case, `/` or `\`, and the
`\\?\` / `\\?\UNC\` prefixes (a share as `\\server\share\…`). A destination outside them
is refused when it is saved or tested, with the reason and the list; one already saved
that a change of the list (or a link that now leads elsewhere) puts outside fails its next
round with the same reason, and its files are never written there. An entry that is no
full path is left out, with a note in the log; a list with no entry left allows no folder.
The setting stays as it is when the web UI saves archive destinations and when a
configuration backup is restored.

- **Files:** one format for serial and network lines (text, CSV, JSON Lines, pcapng, raw
  archive) and one for CAN buses (candump, ASC, TRC, BLF, or the same ones), gzip (not for the
  raw archive), every line or chosen ones (a deleted line's history too, with *every line*).
  A file is made in `data/history/.archive-tmp` and gzip-compressed while it is written; it
  holds at most 256 MB of the history as stored and 256 MB as written (an export cut there goes
  on in the next file). It may not take the data disk below the shared free-space floor and a
  working margin (32 MB, less on a small disk), with what the other destinations' files hold.
  That room lies within the floor the history keeps above the shared one, and the history
  counts the files being made as free: archiving goes on once the histories have filled the
  disk, and never makes the history delete records to make room; without the room the round
  fails and says how much is free. A BLF file holds at
  most 500 000 records (it is made whole before it is sent; the rest goes in the next file).
  Files are made and sent in the archive's own threads, never in the ones the History tab or
  the serial ports use.
- **When:** hourly (the default; a minute or two after the full hour), daily (after local
  midnight) or when a segment of a line closes. Whatever the schedule, a line uploads **at
  once when what the destination has not got yet reaches half of the line's size**, and
  *Upload now* sends at once. When the backups are ticked, a change of `config.json` sends one
  at the next check.
- **No gap, no overlap:** a destination keeps, per line, the number of the last record it got
  and the identity of the line's history (`data/history/archive.json`), and each upload begins
  right after it, also after a restart. Before each try of a file its name, records and
  SHA-256 are noted there too: a round after a lost answer or a crash finds the file in place
  (exactly its size) and finishes it instead of sending it again; a server that does not tell
  the size gets the file again (a duplicate rather than a gap). A `manifest.json` that was
  damaged and written again is still the same history (its segments are), so nothing is sent
  twice. A history that begins again — a
  line's history deleted and turned on again, a mapping or CAN bus id that a restored
  configuration brings back, a lost history folder: its record numbers restart — is sent from
  its first record, and the next file says so ("history began again"). The raw archive is
  sent a segment at a time, once the segment is closed (so `ser2netweb history verify` checks
  each zip on its own): a quiet line's raw archive sends nothing until its segment closes
  (the destination shows *waiting for the segment to close*). Changing a destination's format goes on from the same record (raw
  after text sends the segment the change falls in whole).
- **Each line on its own:** a line that fails, whatever the reason (a folder the destination
  refuses, a full quota, a format whose package is missing), does not stop the others: the
  destination shows *some lines failed* (`state` `partial` in the REST API) with the line and why, and sends *archive_failing* for
  that line from its third failure in a row (then at most once a day while it goes on). The
  line then waits for its own back-off (30 s,
  1, 2, 5 … 30 minutes): it is not made again meanwhile, and once the wait is over a round of
  its own tries it again, whatever the schedule (the page says when; *Upload now* tries it at
  once). BLF needs `python-can`: without it the format is
  refused when the destination is saved. A read of the history that fails in a way that
  may go by (no file descriptor left, a file another program holds, a time-out) is not sent
  at all: the line fails that round, keeps its place and is tried again after its back-off;
  nothing is passed over. Records the line dropped while their file waited or was made (its
  oldest segment, for its size or a low disk) are said as missed (below), never claimed. Only
  a block whose bytes are wrong, read again to be sure, is passed over: the records before it
  go, its records are said in the next file (and its `.sha256`), counted in the status
  (`damaged`) and logged, and the archive goes on after it. Files are made one at a time (the
  disk room for one is taken when it is made, not while it waits), so making them never holds
  up the serial bridges; sending them runs in parallel.
- **A destination that can't be reached** (or where no line went) is tried again by a round
  of its own after 30 s, 1, 2, 5, 10, 20 and then every 30 minutes, whatever its schedule (a
  change tries it at the next check; the waits run on a clock that a clock set back or
  forward does not move; a pending retry survives a restart); from the third failure in a row
  it sends the notification *archive_failing*, then at most once a day while it goes on. A line whose oldest records are about to
  go (its oldest segment holds records a destination has not got, and the line is within two
  segments of its size or the data disk is near the history's floor, where the oldest
  segments of all lines go) sends *archive_behind* and uploads at once, whatever the schedule.
  Records a line dropped before they were sent are counted at the next check (the
  destination's status: *records were dropped before they were sent*;
  `ser2net_archive_missed_records_total`) and said with *archive_behind*, then in the next
  file (a `.sha256` line, and the first line of a text file) and written to the line's
  history as a gap record. The count, and up to which record it went, is kept in
  `data/history/archive-missed.json`: a restart neither counts nor says the same records
  again. The destination's warning stays, also over a restart, until an admin presses
  *Acknowledge* next to it (audited as `archive_missed_ack` with the number acknowledged; a
  later upload does not clear it, the records are still lost). The count stays in the status
  and the metric; the next drop shows the warning again, with its own number, and is said
  with *archive_behind* at once.
  What a server answered goes into the status and the notifications only classified
  (refused, no answer, an FTP reply code, an HTTP status, an S3 error code), never as the
  server's own text.
- **On the destination:** each file goes under a temporary name first
  (`.<name>.<token>.part`, the same for every try of that file from this node, renamed into
  place without replacing anything; S3 objects appear whole anyway), and a
  **`<file>.sha256`** next to it holds its SHA-256 in the form `sha256sum -c <file>.sha256`
  checks, then comment lines: the line, the records and times in the file, its format, the
  line's **chain head** at the upload (an independent copy of the audit log's
  `history_anchor`: `ser2netweb history verify --anchor "<the text after chain head:>"
  data/history/<line>` finds what was cut or changed in the line since) and what was not
  archived. **ser2netweb never deletes or writes over a file there**: a name that is taken
  gets `-2`, `-3` …; keeping the destination's size in bounds is up to the destination (a
  lifecycle rule, a cleanup job). A temporary file a failed try left behind is written over by
  the next try of the same file; one whose name turned out to be taken is deleted (only this
  node's own temporary files, which their token marks, are ever deleted).
- **File names:** a template with the fields `{node}` (this node's name), `{host}`, `{line}`
  (the mapping's or bus's name), `{line_id}`, `{port}` (the serial port, `ttyUSB0`, or CAN
  channel), `{tcp}` (a mapping's TCP port), `{kind}` (`mapping` or `can`), `{date}`
  (`2026-12-13`), `{time}` (`095800`), `{start}` and `{end}` (the first and last record,
  `20261213-095800`), `{date:<strftime>}` (`{date:%Y/%m}` makes two folders), `{utc_date}`,
  `{utc_time}`, `{seq}` (the file's number for this destination and line, `000042`) and
  `{ext}` (`log`, `csv.gz`, `zip` …); free text, `/` for subfolders. A name always ends in its
  format's extension (`.{ext}` is added when the template does not end with it). Times are
  this node's local time (the `utc_*` fields for UTC). Characters that are not safe everywhere
  become `_` (also `..`, and Windows' reserved names); lengths are counted in UTF-8 bytes (a
  field's text at most 64, a folder's name 240, a file's 200: the middle of a longer name is
  cut out, its start, times and extension stay). The form shows what the name would be now.
  The default: `{node}/{line}/{date}/{line}_{port}_{start}_{end}.{ext}`.
- **Configuration backups:** a destination can also receive the configuration
  (`config.json` each time it changes, without the session key `secret_key`, as a downloaded
  backup leaves it out), **only encrypted**: set a **backup passphrase** first (at least 10
  characters). scrypt turns it into two keys of their own (HKDF): an X25519 key pair and an
  authentication key. ser2netweb keeps the **public key and the authentication key** and
  forgets the passphrase: each backup is encrypted to the public key (a new X25519 key for
  each, as `age` does) with an AES-256-GCM key that also comes from the authentication key,
  the whole header bound in, and goes to `{node}/config/{node}_config_<UTC date>_<UTC
  time>.json.enc` (with its `.sha256`, which names the keys but holds none). So neither this
  node nor a copy of its configuration (`config.json`, `backups/`, a downloaded backup) can
  decrypt one, and whoever reads the backups on a destination (each header shows the public
  key) can't make one that decrypts. **The passphrase alone decrypts a backup**: keep it
  somewhere safe, apart from the backups (a password manager, a sealed envelope); without it
  nobody, not ser2netweb either, can read one. Each backup's header names the node
  (`instance_id`), when it was made and its number (larger for each change of `config.json` the
  node backed up, never below the Unix time in seconds, so it never starts again), all
  authenticated, so an older backup put under a newer name is told apart:

  ```bash
  ser2netweb backup decrypt node-a_config_2026-12-13_095800.json.enc   # asks for the passphrase
  ser2netweb backup decrypt FILE.json.enc -o config.json --passphrase-file pass.txt
  # → config.json: …, backup #12 of node 4157e0c2a1b9d3f0, made 2026-12-13T10:58:00+01:00
  #   (and a NOTE when a backup of the same node made later lies next to it)
  ```

  Changing the passphrase gives both keys anew and sends the configuration again under them
  (the backups sent before still open with the old passphrase); removing it stops the backups
  of every destination. A configuration backup goes whenever the destination can be reached,
  also when every line fails. Restoring a local backup (Settings → Configuration backups)
  never brings back the archive destinations or the backup passphrase, not even with the
  traffic-history settings ticked: they stay as they are.
- **Credentials** (passwords, private keys and their passphrases, S3 secret keys) are kept in
  `config.json` like the other secrets there, never shown in a page or answered by the REST API
  (`********` where one is set; a form or a PUT that leaves one blank keeps it), and never
  written to a log. **A stored secret goes only to the destination it was saved for:** when the
  kind, server, port, URL, account, folder, bucket, region, CA file, *I trust this network* or
  *Authenticate as the service account* changes — in the form, the REST API or a *Test
  connection* of the form — every stored secret has to be typed again. *Test connection*
  connects, signs in and checks the folder (it makes it when it is missing; it writes no
  file); at most 6 tests a minute for each admin. A confirmed SFTP host key that changes needs
  the secrets typed again too. Every change of a destination, every test, a confirmed host
  key, the passphrase, *Upload now* and *Acknowledge* are in the audit log (`archive_add`,
  `archive_change`, `archive_delete`, `archive_test`, `archive_host_key`,
  `archive_passphrase`, `archive_upload`, `archive_missed_ack`).
- **Metrics:** per destination `ser2net_archive_up`, `ser2net_archive_failures`,
  `ser2net_archive_last_success_timestamp_seconds`, `ser2net_archive_files_total`,
  `ser2net_archive_uploaded_bytes_total`, `ser2net_archive_missed_records_total`, and per
  destination and line `ser2net_archive_unsent_bytes` and `ser2net_archive_behind`.
- **REST API:** `/api/v1/history/archive` (feature `history-archive`): reading the
  destinations and their status with an admin token; changing, testing or running one is an
  admin's web session's only, no token does it. See [REST API](#rest-api).

### Other nodes and All history

Each node keeps its own lines' history; any node shows the others' too, read through it:

![All history: the lines of this node and of a LAN cluster node](screenshots/10-history-overview.png)

- **LAN cluster** (while the cluster is on): **History** on a cluster node's mapping in the
  cluster panel opens that line's History tab (`/history/nodes/<node ID>/<line>`), with its
  sessions, events, Verify and downloads. They are asked from the node that owns the line
  with signed cluster requests (never the raw key of 2.8) that name the user acting here and
  their role; **that node applies its own rules to them** — a viewer gets no traffic there
  either — and records a download in its audit log as `cluster-peer:<this node>/<user>`.
  Mind the link: cluster nodes that serve plain HTTP carry the traffic of another node's line
  (typed passwords included) across the network in clear, as they carry the mappings'
  settings already — turn on *Admin TLS* on the cluster's nodes where that matters.
- **Remote nodes** of [Fleet updates](#fleet-updates) (added by address and token): their
  history is read with the token this node keeps for them, over the certificate confirmed
  for them (plain HTTP only with *I trust this network*), and **only when that token has
  the scope History: read** there (tick it in the add dialog when the node makes the token,
  or add it to the token on that node later, in place: *Settings → REST API token →
  Scopes…*). A token without scopes — a viewer, operator or admin token pasted for 3.5's
  *Fleet updates* — reads none of it: All history says the token can't read the history
  (give it the scope there, or re-enrol the node). Each request names the user acting here
  (`X-Ser2net-Acting-User: <this node>/<user>`): that node writes it into its audit log with
  a download, marked as a claim (`claimed by the calling node: "…"`; the token is what it
  checks, and only a History: read token's claim is written), and gives each such user
  their own places among its reads and downloads and their own running searches - all the
  calls of one token together, claimed or not, the token's places (4 reads, 2 downloads: the
  name is a claim), and the download place that node keeps for its operators and admins
  stays theirs.
- **This node applies its user's role too**: a viewer here sees no traffic of another node
  (no bytes, no search in them, only the session lists to download), even where the token
  could read it; operators and admins (and a token with History: read here) see it as there.
  Sizes and deletion are changed on the node itself. An open-access visitor (no login) sees
  this node's history only. The other nodes' addresses, versions and errors (the inventory
  the *Fleet updates* page shows admins: a changed certificate, a refused connection, what
  the token may do there) are for admins here too, in every answer: others see their names,
  their state and a plain reason.
- **Downloads pass through as they come**, never held whole here: from a cluster node as a
  stream whose every piece is signed and checked before it is passed on (an altered piece
  never is), from a remote node over its pinned TLS, framed the same way with keep-alives
  (a filtered download that finds nothing for minutes goes on). A download that breaks on the
  way — altered, cut off, the owning node failing half-way — ends broken (the browser shows
  it failed), never as a complete file. At most 8 run through a node at a time, 3 of them for
  one user or token (then `429`). Both nodes' audit logs have it (`history_export` here names
  the node).
- **A node before 3.6.0** has no history to read: its line's page and All history say
  *History needs 3.6 on <node>* (REST: `501 old_node`).

**All history** in the top bar (`/history`; the *History* link and the *History overview*
page before 3.8.0) is every line of every node
— this one, the cluster's and the remote nodes — with its node, kind, size used of its limit,
coverage, hash chain state and its **last archive** (the last upload to an [archive
destination](#traffic-history), where there is one; blank otherwise); deleted lines are
marked, and a node that can't be read is named with the reason. A line opens its History
tab. **Search the sessions** finds sessions on every node by address, user, kind and time
range — who talked on which line, from where and when, never the traffic itself — newest
first, each linked to its line.

### Metrics and notifications

`/metrics` has per line `ser2net_history_bytes`, `ser2net_history_limit_bytes`,
`ser2net_history_coverage_seconds`, `ser2net_history_recording`, `ser2net_history_paused`,
`ser2net_history_chain_ok` (once checked), and since the start
`ser2net_history_written_bytes_total`, `ser2net_history_gaps_total` and
`ser2net_history_dropped_total{unit="bytes|frames|records"}`. The notifications
*history_paused* (a line's history can't be written), *history_gap* (traffic it could not
record) and *history_broken* (its hash chain) are off until ticked in *Settings →
Notifications*.

**Personal data:** the history holds user names, client addresses and, for operators and
admins to see, the traffic as it was, passwords typed to a device included (nothing is
redacted). See [PRIVACY.md](PRIVACY.md); turn it off for a line, or make it smaller, where
that is too much.

---

## REST API

Alongside the browser UI, a JSON API at `/api/v1` for automation. Authenticate with
`Authorization: Bearer <token>`; generate the token under **Settings → REST API token**
(shown only once). Full description: `GET /api/v1/openapi.json`.
**Your own tokens:** under **Settings → Access tokens** every signed-in account makes tokens
for itself (a script, the `ser2netweb-can` client): such a token acts as you, with your role
as it is now and at most the role you give it, and the audit log names you and the token
(`alice (token:laptop)`). Revoke it there; deleting the account deletes its tokens, and a
version without them (3.1 and older) drops them. An admin sees and revokes everybody's, and
can switch them off for every account (the switch at the end of *Access tokens*;
`"personal_tokens_enabled": false` in `config.json`): no account can make one then, and the
tokens there are refused with 401 (`personal access tokens are switched off`), an open CAN
stream's too, until they are switched on again; they are kept, not deleted, and a CAN
adapter lent over USB/IP with one of them goes back. On is the
default, and the tokens under *REST API token* are not affected. A version without the
switch (3.3 and older) doesn't know it: there the accounts' tokens work again, and its first
save of `config.json` drops the key, so after upgrading again the switch is on until an
admin switches it off once more. That goes for an update that puts the version before back
by itself (*rolled back*, see [Updates](#updates)) too: after one, look at the switch.

```bash
TOKEN="s2n_..."   # generated in Settings
# all mappings (config + live status)
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings
# create a mapping
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"PLC-1","kind":"net","serial":{"port":"/dev/ttyUSB0","baudrate":9600},
       "network":{"mode":"server","bind_ip":"0.0.0.0","port":4001}}' \
  http://HOST:8080/api/v1/mappings
# change some fields only (JSON merge patch): here the TCP port
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/merge-patch+json" \
  -d '{"network":{"port":4002}}' http://HOST:8080/api/v1/mappings/<id>
# start / stop / restart
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/stop
# record the traffic for 15 minutes, then list and fetch the trace files
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"minutes":15}' http://HOST:8080/api/v1/mappings/<id>/capture
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/traces
curl -H "Authorization: Bearer $TOKEN" -O http://HOST:8080/api/v1/mappings/<id>/traces/<id>-capture.log
```
Endpoints: `GET/POST /mappings`, `GET/PUT/PATCH/DELETE /mappings/{id}`,
`POST /mappings/{id}/{start|stop|restart}`, `GET /mappings/{id}/default`,
`POST /mappings/{id}/{save-default|revert}`, `GET /live-changes`,
`POST /live-changes/{save-default|revert}`, `GET/DELETE /mappings/{id}/traces`,
`GET/DELETE /mappings/{id}/traces/{name}`, `POST/DELETE /mappings/{id}/capture`,
`POST /import`, `GET /status`, `GET /ports`,
`GET/PUT /pools` (the port pools with their state; `PUT` replaces them all:
`{"pools": [{"name": "lab", "port": 3000}]}`, also `bind_ip`, `enabled`, `rotate`),
`GET /metrics`, `GET /info` (ser2netweb's version, the API's version and its `features`),
`GET /health` and `GET /openapi.json` (both unauthenticated).
**Change history** (`change-history` in `features`, [Change history](#change-history)):
`GET /config/versions` (`?mapping=<id>` / `?can_bus=<id>`: the versions that changed it)
answers `{"versions": [{"id", "kind", "time", "written_by", "current", "readable",
"previous", "changes": {"mappings": [{"id", "name", "change"}], "can_buses": [...],
"settings": [...], "settings_hidden"}, "author": {"user", "via", "time"}, "who": [{"time",
"user", "action"}], "who_more"}]}` (`id`: `live`, `default` or a backup's file name;
`author` and `who` for operator and admin tokens: `via` is `web`, `rest`, `cluster`, `cli`,
`signal`, `system` or `file`, with `ip` and `what` (the request) for an admin token;
`author` is `null` for a version written before 3.6.0, whose `who` are the audit records
near its time, with `detail` and `ip` for an admin token). `GET /config/diff?from=<id>&to=<id>` (`to`: `live` when
left out; also `?mapping=` / `?can_bus=`) answers `{"from", "to", "same", "mappings":
[{"id", "name", "change", "fields": [{"path", "from", "to", "secret"}]}], "can_buses": [...],
"settings": [{"section", "change", "fields"}], "settings_hidden"}` (a value left out: that
version has no such setting; a secret only as `"********"`; the settings sections other
than `pools` for an admin token only). `POST /config/restore` with `{"version": "<backup>",
"mapping": "<id>"}` (or `"can_bus"`, an admin token) answers `{"kind", "id", "name",
"version", "as_new", "changed", "secrets_missing", "databases_left", "saved": false,
"live_change"}`: a live change, checked as an edit (`400`), `404` for an unknown version
or an id it doesn't have, `409` for a backup that can't be read. The secrets stay the
current item's where the version uses the same endpoint; `secrets_missing` lists those the
version has set that are empty now and must be filled in (a `PATCH`): `{"field", "reason":
"none" | "endpoint", "differs": [...]}`; `transmit_off` what of a CAN bus's sending comes
back off (`bus.listen_only`, `bus.loopback`, `tx.periodic[<id>] (0x<identifier>)`,
`signals.autostart`, `tx.enabled`). In `GET /config/versions`, `"pending": true` marks a
version whose `changes` are not worked out yet (a later call has them), and `kept` a version
an admin keeps (`config-keep` in `features`): `null`, or `{"note"}` with `by` and `time` for
operator and admin tokens. `PUT /config/versions/<backup>/keep` with `{"note": "..."}` (the
body is optional; an admin token, `403` for the others) keeps one, a kept one gets the new
note; `DELETE` the same stops keeping it. Both answer `{"version", "kept", "changed",
"kept_count", "kept_max"}` (`changed`: `false` when it was kept with that note already, or
was not kept); `400` for a note that is not one line of text of at most 200 characters,
`404` for an id that is no backup (`live`, `default` included), `409` `kept_limit` when 10
are kept already, `409` `kept_unreadable` while `backups/kept.json` can't be read (then
`GET /config/versions` answers `"kept_unreadable": true` and shows no `kept`; nothing is
pruned, so the backups grow until the file is fixed or removed).
A mapping's bootloader (API 1.12.0, feature `change-history-bootloader`): for operator and
admin tokens a mapping's board settings and default environment are its fields in
`/config/diff` (paths `bootloader.type`, `bootloader.options.…`, `bootloader.custom.…`,
`bootloader.credentials`, `bootloader.default.…`), and a mapping whose only change is its
bootloader is in `/config/versions` with `"only_bootloader": true` (also for `?mapping=`); a
viewer token gets nothing of it. The settings section `bootenv` holds the profiles and the
reset queue. `POST /config/restore` of a mapping adds `"bootloader"`: `restored` (an admin
token: its board settings and default environment are back as the version has them,
written to `config.json` at once; `changed` stays the mapping's own settings), `same`,
`left` (with `"bootloader_left_reason"`: `admin_only` — an operator token's restore leaves
it when an admin's would change it —, or `invalid`: what the version has can't be used now)
or `none` (no bootloader in the version nor now); and when they apply `"bootloader_problem"`
(the version's board settings were left: why), `"bootloader_default_problem"` (its default
environment was left: why — the board settings and the default environment come back each
on its own), `"bootloader_secrets_missing"` (`["credentials.webhook_url", …]`: set in the
version, empty now; never taken from it), `"bootloader_reset_none": true` (its webhook reset
came back as none: no URLs now) and `"bootloader_profile_missing"` (the restored default
environment's profile, gone: kept as it is).
```bash
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/config/versions
curl -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/config/diff?from=config-20261212T101500Z.json&mapping=<id>"
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"version": "config-20261212T101500Z.json", "mapping": "<id>"}' \
  http://HOST:8080/api/v1/config/restore
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"note": "before the firmware update"}' \
  http://HOST:8080/api/v1/config/versions/config-20261212T101500Z.json/keep
```
**CAN buses** (`can` in `features`): `GET /can/adapters`, `GET/POST /can/buses` (creating,
changing and deleting a bus takes an admin token), `GET/PUT/PATCH/DELETE /can/buses/{id}`,
`POST /can/buses/{id}/{start|stop|restart}`, `GET /can/buses/{id}/default`,
`POST /can/buses/{id}/{save-default|revert}`, `GET /can/buses/{id}/status`, `.../ids`,
`.../frames?after=SEQ&limit=N` (the ring buffer), `POST .../send` (one frame or a list,
`{"id": "123", "data": "0102"}`; each frame's result once its echo came, within a second),
`GET/POST .../periodic`, `DELETE .../periodic/{job}`, `PUT .../settings` (bit timing and
modes now: a live change of the bus), `POST .../flush`, `POST .../busrestart`, `POST/DELETE .../lock`. The
live traffic is a WebSocket at `/api/v1/can/buses/{id}/stream` (subprotocol
`ser2netweb.can.v1`) with the same token, or the web UI's sign-in. Lending a bus's USB
adapter (exclusive mode): `GET/POST/DELETE /can/buses/{id}/lend` (`can-lend` in `features`);
the CAN guide: [`docs/CAN.md`](CAN.md).
A bus's tools (its page has a tab for each): `GET .../diagnosis` (what is most likely wrong,
worst first, with what to try) and `GET /can/health` (this computer's CAN side: kernel,
modules, USB adapters, the helper; also logged at start-up); the bit-timing calculator, which
needs no bus, `GET /can/bittiming?controller=mcp2515&clock=8000000&bitrate=125000` (every
valid setting, the registers, what Linux picks; Kvaser, STM32 bxCAN/FDCAN, FlexCAN, MCP2515,
SJA1000, ESP32 TWAI) and `GET /can/bittiming/registers?controller=bxcan&BTR=0x001E0003`;
jobs, run as the token's user through the bus's transmit policy: `POST .../jobs
{"kind": "canfdtest", "params": {...}}` (`canfdtest`, `sequence`, `id-sweep`, `generator`,
`timing-matrix`, `latency`, `expect`, `responder`, `bitrate-scan`; `GET .../jobs` lists their
parameters), `GET .../jobs/{job}`, `DELETE` cancels it, `.../result?format=json|csv`;
databases: `PUT .../databases/{name}` (a DBC, ARXML, KCD or SYM file as the body, up to
16 MB, admin token), `GET .../signals` (the decoded values), `.../signals/history`,
`.../signals/decode?id=123&data=0102`, `POST .../signals/send {"message": "Engine", "values":
{"Speed": 50}}` (counters and checksums of `signals.e2e` filled in); the rest-bus simulation:
`GET .../restbus`, `POST .../restbus/start {"nodes": ["GW"]}`, `.../stop`, `PUT
.../restbus/values {"message", "signal", "value"}`; recordings (`can-record` in
`features`): `GET .../recordings`, `GET/DELETE .../recordings/{name}`, `GET .../ring?format=
pcapng&last_s=60` (the recent frames as a file), `POST .../captures {"start": {"kind":
"frame", "can_id": "1A5"}, "pre_s": 5, "post_s": 10}`, `POST .../replays` (`{"file": ...}`
or the log file as the body), `/can/timelines` (operator tokens); a live pcapng stream:
`GET .../pcap`; `POST .../identify` blinks the adapter's LED. A bus's `alerts` and `mqtt` sections are
settings (`PATCH /can/buses/{id}`); the MQTT passwords are never in an answer (`********`),
and a blank or masked one sent back keeps the stored one (`null` removes it). The web UI's own endpoints
(`/api/status`, the dashboard's table, which answers `204` or only the changed counters to a
page that sends back its `X-Content-Hash`) are for the browser: scripts use `/api/v1`.

**Live and default settings** (`live-settings` in `features`, API 1.7.0): a change through
the API is live, as one in the web UI ([Live and default settings](#live-and-default-settings)):
its answer has `"saved": false`, every mapping and CAN bus in an answer has `live_change`
(`null`, `"changed"`, `"added"`), and a restart of ser2netweb runs the default again. **A
script that changes mappings or CAN buses has to save its change as default to keep it
across a restart:**
```bash
# what differs from the defaults
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/live-changes
# keep one mapping's change, or put it back to its default
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/save-default
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/revert
# several at once (no body: every live change; CAN buses need an admin token)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"mappings": ["<id>", "<id2>"]}' http://HOST:8080/api/v1/live-changes/save-default
```
`GET /mappings/{id}/default` answers the default (`404` for a mapping that exists live
only; secrets masked for a viewer token, as `GET` masks them). `POST .../save-default` and
`.../revert` work for a mapping deleted live too and answer `{"id", "name", "change",
"saved", "live_change"}` (`change`: the live change it had, `null`: there was nothing to
do; `warnings`: what was put back but did not start); `GET /can/buses/{id}/default`,
`POST .../save-default` and `.../revert` the same for a CAN bus (admin token, as its edits).
`POST /live-changes/save-default` and `/live-changes/revert` take `{"mappings": [...],
"can_buses": [...]}` (a kind left out: none of it, `null`: all of it, no body: everything;
another key: `400`), all or nothing; an operator token gets `403` when CAN buses are part
of it, and its call never takes a CAN bus. Errors: `404` for
an id neither live nor saved, `409` (`conflict`) when the result would clash with the
version of another mapping or bus that the call leaves out (the detail names it: take it
too, or all), `500` when `config.json` can't be written. `PATCH /mappings/{id}` takes
`If-Match` too (`412` when stale). GET /live-changes: `{"count", "mappings": [{"id", "name",
"change"}], "can_buses": [...]}`, also what was deleted live (`"removed"`).

**`PUT` replaces the whole mapping.** Every field the body leaves out gets its default, as in
a new mapping: listen on `0.0.0.0` port 4001, no client allow-list, not read-only, enabled
(a stopped mapping starts), TLS, MQTT and the trace off, no USB identity (`serial.match`),
and `kind` `net` (a serial↔serial bridge becomes a network listener). So either `GET` the
mapping, change it and `PUT` all of it back, or use **`PATCH`**: an RFC 7396 JSON merge patch
that changes only what the body names. An object merges into the stored one
(`{"network":{"port":4002}}` keeps the bind address and the allow-list), a list or a value
replaces it, and `null` resets a field to its default (`{"network":{"allowed_client_ips":null}}`).
The result is checked like any edit; a refused patch changes nothing (HTTP 400). A change
is live until it is saved as default (above); a save as default keeps the previous
configuration in `backups/`.
**Trace files:** `GET /mappings/{id}/traces` lists a mapping's trace files (`name`, `size`
in bytes, `time` last written as Unix time; also `tracing`, the `file` written now and
`capture_until`). Listing them and downloading one (`GET .../traces/{name}`, recorded in
the audit log) need an **operator or admin token** — traces hold what is sent to the device
too, and a viewer gets no Trace files tab in the web UI either (`403` for a viewer token). `DELETE .../traces/{name}` deletes one file, `DELETE .../traces` all of them (a trace
that is on goes on in a new file). `POST /mappings/{id}/capture` with `{"minutes": n}`
(1 to 1440) starts a timed recording as the Trace files tab does, again while one runs sets a
new end, `DELETE .../capture` ends it; a mapping that is traced by its `trace_both` answers
`409`. `options.trace_until` (when the capture ends) is read-only: a `PUT`, `PATCH` or
`POST /mappings` ignores what its body has there (a `PUT` without it keeps the capture),
and so do imports; a copy of a mapping has no capture.
`GET /mappings/{id}` answers the mapping's revision in `ETag`: send it back in `If-Match`
with a `PUT`, `PATCH` or `DELETE` to change the mapping only if nobody changed it since (else `412`,
`precondition_failed`); without `If-Match` they work as before.
Start and stop are idempotent: starting a mapping that already runs with its settings, or
stopping a stopped one, changes nothing (`"changed": false`; its clients, serial port and
MQTT connection stay) — use `restart` to restart a running mapping, e.g. to send its open
string again (a renewed TLS certificate at the same paths is also read by a reload of
`config.json`, without dropping clients). A `PUT` or `PATCH` with the mapping's own
settings changes nothing either.
A value may be sent as text (`"9600"`, `"false"` is false); one that is not of the setting's
type is refused with `400` and the setting's path (`serial.baudrate: "fast" is not a whole
number.`). A protective switch (`read_only`, `tls`) takes only JSON `true` / `false`: text is
refused (`network.read_only: use true or false (JSON booleans), not a string.`), and so is an
import of such a file. In a hand-edited `config.json`, text in a protective switch
(`read_only`, `tls`, `require_login`, `tls_verify`, `start_tls`, `mask_personal_data`, the
MQTT `tls_check_hostname`) keeps it on unless empty, as before 2.9.0, with a start-up note. The switches that turn something on only when set to
JSON `true` (`dual_stack`, `udp_broadcast`, `disconnect_without_device`, `open_on_connect`, `poll_with_clients`,
the MQTT `tx_enabled`, `proxy_hsts`, `email_separately`) refuse text as
well; in a hand-edited `config.json` it leaves them off, with a start-up note. Keys that are
not settings are ignored and named in the response's `warnings` list. An unexpected server error is a JSON `500` too.
A mapping's content rules are `options.content_rules` (a list of `{"name", "match",
"pattern", "direction", "min_interval_s", "enabled", "disabled_reason"}`; the API feature
`content-alerts`; left
out of an answer when there are none): one that can't be used is refused with `400` and
the reason (`Content rule 1: its search took longer than 100 ms on a test text, ...`), one
whose regular expression may take long is taken with a `warnings` entry; see
[Content alerts](#content-alerts).
A change that can't be saved changes nothing: `400` (`validation`) when the configuration
would not validate — a start that would share a serial port, an MQTT client ID, a
Sparkplug B edge node or a command topic with another enabled mapping, for example — and `500` (`save_failed`) when `config.json` can't be written (a full or
read-only disk; now that a change is live, only a save as default writes it). A stop
always stops.

**Many mappings in one change:** `POST /import` takes what **Settings → Mappings export / import**
writes or `GET /mappings` answers (`{"mappings": [...]}`), a whole `config.json` (only its
mappings are used) or a classic `ser2net.yaml` / `ser2net.conf`. `?mode=merge` (the default)
updates a mapping with the same id, else the same name, and adds the others (a mapping it
updates keeps the settings the body doesn't have);
`?mode=replace` makes the body's mappings the only ones. It is one save — one backup, all
or nothing: a result that isn't valid (two mappings on one port, ...) is refused whole
(HTTP 400) and nothing changes. The CAN buses of an export or a `config.json` (`can_buses`)
are imported the same way with an admin token only (another token's import leaves them out,
with a warning); a body without them leaves the CAN buses as they are. So are the mappings'
bootloaders of the body (3.9.0, feature `import-bootloader`: the `bootenv` of an export or a
`config.json`, taken as the import form takes them — see *Bootloaders travel with their
mappings* in [Configuration & state files](#configuration--state-files)): another token's
import leaves them (a warning; `bootloaders_left_out`), and each mapping's row has its
`bootloader` after the import (`type`, `profile`, `from`: `file`, `kept`, `left` or `none`,
`left_out`: the parts of the body that can't be used, `changed`, `secrets_missing`: the
secret fields to fill in) and `notes`. `?dry_run=true`
answers what it would do (each mapping added, updated, unchanged or removed, and why it
would be refused) without changing anything:
```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  --data-binary @ser2netweb-mappings.json "http://HOST:8080/api/v1/import?mode=merge&dry_run=true"
```
**Prometheus with the token:** `GET /api/v1/metrics` answers the same metrics as `/metrics`
(which needs a web UI session) to any API token:
```yaml
scrape_configs:
  - job_name: ser2netweb
    metrics_path: /api/v1/metrics
    authorization:
      credentials_file: /etc/prometheus/ser2netweb-token   # the token, e.g. a viewer one
    static_configs:
      - targets: ["HOST:8080"]
```
The token has the role chosen when it was generated (*Change the role only* changes it and
keeps the token): a `viewer` token may only read (GET)
and gets stored secrets (the MQTT password and client key password, a mapping's TLS key
password) masked as
`********`; a `PUT` or `PATCH` that sends that mask back keeps the stored password. An `api_token_role` in `config.json` that is not a
role counts as `viewer`, and the start-up log says so.

**One token per client:** under **Settings → REST API token → More tokens** an admin adds
named tokens next to that one, each with its own role (`viewer` reads only, `operator` may
also change) and, if wanted, an expiry in days — say a read-only token for Prometheus or a
dashboard and a write token for the deployment script, so not every client holds a token
that can change mappings. The audit log names the token that acted (`api-token:NAME`; the
first token stays `api-token`), revoking one leaves the others working, an expired one gets
HTTP 401 `{"error":"unauthorized","detail":"API token expired"}`, and Settings shows when each
was last used (since ser2netweb started; never written to disk). The first token works as before
(`api_token_hash` / `api_token_role` in `config.json`); named tokens are kept in
`api_tokens`, which 2.8 and older drop (their first token keeps working). Two more roles
(3.5.0) are **scopes** for another node's *Fleet updates* page: **Fleet: monitor** reaches
`GET /api/v1/info`, `/status`, `/health` and `/updates` only, **Fleet: monitor and update**
also `POST /api/v1/updates`, `/updates/install` and `/updates/approve` (*Fleet updates*
under *Updates*); every other route refuses them. They are kept in `scoped_api_tokens`,
which a release before 3.5.0 drops: there they stop working. Two more scopes (3.6.0):
**History: read** reaches the traffic history's reading calls only (below) and
`GET /api/v1/info`; **Bootloader: apply** (`bootenv-apply`) reaches only the
[bootloader environment](#bootloader-environment)'s calls (`/api/v1/bootenv/...`,
`/api/v1/mappings/<id>/bootenv...`) and applies there as an admin does, in every mode. A
release before 3.6.0 ignores a token with only these (it stops working there; see below).

**Several scopes on one token** (3.6.0): the role **Scopes (tick them below)** makes one token
with the scopes ticked — say *Fleet: monitor* and *History: read* for another node that
shows this node's updates and its history — which reaches what any of them reaches, nothing
else. A token's scopes are changed in place by an admin in the web UI (**Scopes…** on its
row; for scripts of an admin's session, `PATCH /api/scoped-tokens/{id}` `{"scopes": [...]}`
with its `X-CSRF-Token`): whatever uses it keeps working without a new token, and the audit
log has `api_token_scopes`. Scopes are credentials, so **no API token changes them**, an
admin's neither (`PATCH /api/v1/scoped-tokens/{id}` answers `403`); an admin's token lists
them (`GET /api/v1/scoped-tokens`, never a token or its hash). `GET /api/v1/info` names them
in `caller.scopes`. In `config.json` such a token has `"scopes"` (all of them) and `"scope"`,
the one a release before 3.6.0 reads: the narrowest fleet scope it has (*Fleet: monitor*
before *Fleet: monitor and update*), else one 3.5 does not know. So after a downgrade a token
with a fleet scope keeps exactly that one there (fleet monitoring goes on), one without is
ignored there — never with more than it had. Where an edit by hand makes `"scope"` say less
than `"scopes"`, the token keeps what both give it (a note at the start). A scope this release
does not know (one of a later release) is left out with a note; a token left with none is
ignored, and reaches nothing.

**Traffic history** ([Traffic history](#traffic-history); API 1.10.0, feature
`traffic-history`):
`GET /history` lists every line (`key`: `m-<mapping id>` or `c-<bus id>`, `label`, `kind`,
`used`, `limit`, `oldest` / `newest` in ns, `coverage_s`, `recording`, `paused`, `chain`,
`deleted`); `GET /history/{key}` one of them. `GET /history/{key}/sessions?from&to&cursor&limit`
pages the sessions newest first (`next`: the cursor of the next page).
`GET /history/{key}/events` pages the events (`from`, `to`: RFC 3339 or epoch ns; `session`,
`dir` (`to`, `from`, `A>B`, `B>A`), `type` (comma-separated record types), `q` (text), `qhex`
(bytes), `can_id` / `can_mask` (hex); `cursor`, `limit` 1–5000 (500), `order` `asc` / `desc`;
`text=1` adds a mapping's bytes as text, `modbus=1` the Modbus frames, on by default for a
Modbus gateway); the answer has `events` (`no`, the cursor; `ts` in ns; `type`; `sid`; a data
record's `dir`, `len` and, for a token that sees the traffic, `hex`, `can_id`, `text`,
`modbus`; a JSON record's `attrs`; a viewer token gets no `meta`), `next`, `complete`
(`false`: cut short by the limit, at about 8 MB of answer, by the 3-second budget or by a
newer page of the same token on the line: go on with `next`), `full` (the page ended at its
limit or size), `cancelled` (a newer page ended it), `last` (where a tail goes on with
`order=asc`) and the page's `sessions`. The newest page shows what was written, a second old
at most. `GET /history/{key}/export?format=` text, csv, jsonl,
pcapng, candump, asc, trc, blf, raw, sessions-csv or sessions-json, with the same filters,
`gzip=1`, `utc=1`, `content=hex|text|both` (text) and `modbus=1`, streams the file (audited
as `api_history_export`; `HEAD` answers the headers only and is not audited; `400` for a BLF
of more than 500 000 records, `501` for BLF without python-can, `507` without room for it).
`from` and `to` are times of the years 1 to 9999 (else `400`). Every reading call answers
`429` while the token runs 2 of them (2 downloads) or everybody 8 (4, one of them kept for
operator and admin tokens; a viewer token's session lists: 1, and 2 for all viewers): try
again after `Retry-After`. A download whose client takes less than 1 KB/s for a minute is
broken off. `GET /history/{key}/verify`
checks the hash chain (`status`: verified, broken, empty; `broken_at`, `problem`).
`GET /history/settings` answers the sizes and the disk. A viewer token gets the events without
the traffic, and `403` for a search in it or a download that holds it; operator and admin
tokens and History: read get it all. **No token changes a size or deletes** (`PUT
/history/settings`, `PUT /history/{key}/settings`, `DELETE /history/{key}` answer `403` to
every token, an admin's too): an admin does that in the web UI.

**Archive destinations** ([Archive destinations](#archive-destinations); API 1.10.0, feature
`history-archive`). A destination sends the history off the host and holds credentials, so
**no token changes, tests or runs one** (an admin's own access token neither): every call
below but the three `GET`s answers `403` to every token; an admin does those in the web UI,
whose page makes the same calls under `/api/history/archive/...` (an admin's session, the
`X-CSRF-Token` header), audited. The `GET`s take an admin token (the REST API token with the
admin role, an admin's own access token; `403` for operator, viewer and scoped tokens):
`GET /history/archive` lists the destinations with their `status` (`state`: idle, uploading,
ok, failing, host-key, unavailable, off; `last_ok`, `error`, `failures`, `next_try`,
`next_due`, `files`, `bytes`, `missed` and `missed_acknowledged` (the records dropped before
they were sent, and of them what an admin acknowledged), `last_file`, `unsent` per line,
`behind`, `lines`:
each line's watermark `no` and file number `seq`), what kinds there are (and which miss their
package), the formats, schedules and template fields; `GET /history/archive/{id}` one
destination; `GET /history/archive/preview?template=&line=&format=&gzip=` the name a file
would get now. A destination's answer has its secrets as `********` where set. The web UI's
calls: `POST /history/archive` adds one (`name`, `protocol`: folder, sftp, ftps, ftp, smb, webdav, s3; `host`, `port`, `url`,
`username`, `folder`, `bucket`, `region`, `s3_addressing`, `ca_file`, `plain_trusted`,
`credentials`: `password`, `ssh_key`, `ssh_key_passphrase`, `secret_key`; `format`,
`can_format`, `gzip`, `lines` (`[]`: every line), `schedule`: hourly, daily, segment;
`template`, `backups`, `enabled`); `PUT` (the fields given change; a secret left out, `""` or
`********` stays, `null` removes it) and `DELETE /history/archive/{id}`; `POST
/history/archive/{id}/test` (or `POST /history/archive/test` with a destination not saved
yet; `id` there takes a saved one's secrets) connects, signs in and checks the folder, writing
no file: `ok`, `detail`, and for an SFTP server whose key is not the confirmed one
`host_key`, `fingerprint`, `changed`; `PUT /history/archive/{id}/host-key` `{"host_key":
"ssh-ed25519 AAAA…"}` confirms it; `POST /history/archive/{id}/upload` starts a round now
(`202`); `POST /history/archive/{id}/acknowledge` (body `{}`, or `{"missed": N}`: the count
shown, acknowledged up to it) clears the warning of the records dropped before they were
sent (`acknowledged`: how many, and the `status`); `PUT /history/archive/passphrase`
`{"passphrase": "…"}` sets the backup passphrase
(`null` removes it), which is never answered. A failing line's own back-off is in its status
as `line_next_try`, records of a block that can't be read as `damaged`.

**Other nodes' history** (feature `history-fleet`; [Other nodes and All
history](#other-nodes-and-all-history)): `GET /history/overview` lists every node
(`node`: this node's and a cluster node's node ID, `fleet:<id>` for a remote node of *Fleet
updates*; `name`, `kind` `self` / `peer` / `remote`, `status` `ok` / `old` / `unreachable` /
`forbidden` / `busy` / `error`, `detail`; `addr`, `url`, `version` and `detail` of the other nodes for
an admin's token only, empty for any other) with its `lines` (as `GET /history`, plus
`archived`: the last upload to an archive destination, epoch seconds, or `null`);
`?nodes=local` this node only. `GET /history/search?address&user&kind&from&to&line&limit&nodes`
searches the sessions of every node's lines (metadata only, newest first; `nodes`: `all`,
`local` or node IDs; `truncated`: more matched than `limit` (at most 1000); `complete: false`
(at the top and in that node's `nodes` entry): a node's search stopped at its 3-second budget,
or it did not run there - `status` `busy` (no place for it there now) or `error` (no answer);
one search per user at a time). `GET /history/nodes/{node}`, `/history/nodes/{node}/{key}` and
its `/sessions`, `/events`, `/export`, `/verify` are the calls above for another node's line,
through this node: the token's role applies here too (a viewer token gets no traffic), and that
node's rules there. A node before 3.6.0 answers `501` `old_node` ("history needs 3.6 on
<node>"), one that does not answer `502`; a remote node whose token has no History: read there
`403`; an answer of another node larger than this node takes `413` (ask for fewer records);
more than 8 downloads through this node at a time, or more than 3 of one user or token, `429`.
A `HEAD` of `/export` is a `HEAD` there: the headers, nothing made, not audited.
The `detail` of another node's error is that node's own text for an admin's token, a plain
one ("<node> does not answer") for any other.

**Console commands, sequences and file transfers** (API 1.10.0, feature
`console-sequences`; [the user side](#console-commands-and-sequences)): an operator or admin
token (a viewer token gets 403, reading too). `GET /api/v1/console/library?mapping=<id>`
lists the shared items, that mapping's and — with a personal access token — your own;
`POST /console/library` adds one (the item's JSON plus `"level"`: `shared` needs an admin's
token, `mapping` with `"mapping"`, `personal` a personal access token), `PUT` / `DELETE
/console/library/<item id>` change or delete it. `POST /console/preview` answers the steps
with the values filled in. `POST /console/run` runs a library item (`"item"`) or one given
whole (`"sequence"`, `"command"`) on one mapping (`"mapping"`, `"params"`) or many
(`"targets": [{"mapping", "params"}]` or `"csv"`), and answers 202 with the job (or the bulk
run and its jobs); a repeating command takes `"repeat_for_s"` (default 3600, at most 86400)
and `"repeat_count"` (its `progress.ends_at` says when it ends). `?wait=N` (at most **60**
seconds: reverse proxies such as nginx cut a
request after 60 s by default) answers 200 once the job ended, or 202 after N seconds; a
longer job is polled with `GET /console/jobs/<job id>` (`?wait=` there too,
`?transcript=N` adds its last N transcript entries), its transcript is
`GET /console/jobs/<job id>/transcript` (a text file), `POST /console/jobs/<job id>/stop`
stops it, `GET /console/bulks/<id>` and `POST /console/bulks/<id>/stop` do it for a bulk
run. `GET /console/mappings/<id>/writers` says whether a job can run there, who else writes
now and which job holds the port. A refusal: 409 `unsupported` (`reason`: `kind`, `modbus`,
`read_only`, `stopped`) or `busy` (`job`: the id of the job that holds the port), 400
`validation` (`path`: the part that is wrong; `rows` for a bulk run), 429 `limit`.
```bash
# run a saved sequence with its values, and wait up to 60 s for the result
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<item id>","mapping":"<id>","params":{"ipaddr":"10.0.0.7"}}' \
  "http://HOST:8080/api/v1/console/run?wait=60"
# the same on two boards at once, each with its own address
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<item id>","csv":"mapping,ipaddr\nboard-1,10.0.0.11\nboard-2,10.0.0.12"}' \
  http://HOST:8080/api/v1/console/run
# send a file with YMODEM (start loady on the device first), then follow it
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
  --data-binary @u-boot.itb \
  "http://HOST:8080/api/v1/console/transfers?mapping=<id>&protocol=ymodem&name=u-boot.itb"
curl -H "Authorization: Bearer $TOKEN" "http://HOST:8080/api/v1/console/transfers/<job id>?wait=30"
```
`POST /console/transfers` takes `protocol` `xmodem`, `xmodem-1k` or `ymodem` and the file as
the body (or a multipart form with `file` parts: several for YMODEM), 64 MB at most;
`POST /console/transfers/<job id>/cancel` cancels it.

**Bootloader environment** (API 1.10.0, feature `bootloader-env` — a **preview**: `GET
/info` lists it under `"preview"` too; [the user side](#bootloader-environment)): operator or admin tokens, or one with the scope
`bootenv-apply`. Profiles: `GET/POST /bootenv/profiles`, `GET/PUT/DELETE
/bootenv/profiles/<name>` (credentials REDACTED; a `PUT` that sends REDACTED keeps them;
`POST` with `"text"` or `"from_snapshot"`; admins). A board: `GET
/mappings/<id>/bootenv` (or `POST .../bootenv/pull`) reads it into a snapshot,
`GET/PUT/DELETE /mappings/<id>/bootenv/<name>` (also `.../bootenv/vars/<name>`; a name
that is no strict name answers 400; the pages read with `POST .../vars/<name>/read`) one
variable,
`POST /mappings/<id>/bootenv/apply` a profile (`{"profile", "values", "mode": merge | exact |
factory, "method": auto | A | B | C, "verify": "reboot", "save": false, "reset": true |
false, "reset_first": true, "ack_unsaved": true, "new_board": true (admins), "force": true,
"ram_addr", "expect": {"serial#": ...}}`; a reset needs one set in the mapping's board
settings, and none is made after an unknown `saveenv` without `ack_unsaved`), a
text — a multipart form with
`file` and the same fields, a `text/plain` body with them in the query, or `"text"` in
JSON — written exactly as it is, without parameters (`"profile"` then names the profile whose profile-only options — method, protected variables, … — are used,
`"save_as_profile"` keeps it) — or, with neither, the mapping's default environment;
`POST .../bootenv/factory` a factory reset. `GET/PUT/DELETE /mappings/<id>/bootenv/default`
the default environment (its difference with the last snapshot, `dirty` and
`power_on_pending` — a two-step reset's power-on request not answered yet — in `GET`; the
board stays); `GET/PUT /mappings/<id>/bootloader` (API 1.11.0, feature `bootloader-board`)
the mapping's board — its bootloader's `type` (`none`, `uboot` or `custom`) and the
connection settings every job on it uses: `options` (prompt, pacing, `autoboot`, `reset`,
`linux`, …), the `custom` templates and the `credentials` (REDACTED; sending REDACTED keeps
one, `""` clears it); `PUT` an admin's, a key left out takes its default; `GET` gives its
`rev`, and a `PUT` that sends it back (optional) is refused, 409 `changed` with the current
`rev`, when the board changed since. Every job on a
mapping of type `none` answers 409 `no_bootloader`; a profile of the other type than the
board, 400 (path `profile`).
`GET /bootenv/rows` gives every mapping's `{"type", "status", "dirty"}` at once (`status`:
`same` or `differs` — its newest snapshot against its default environment —, `unread`,
`no_default`, `problem` — the default can't be used, also before a snapshot —, `""` for
type `none`); `GET /bootenv/mappings` and
`/bootenv/defaults` have `"bootloader": {"type", "status"}` per mapping, and a profile's
`legacy_board` says it still carries 3.7's board settings (kept, not used);
`GET/PUT /bootenv/settings` the reset queue per PDU (`{"reset_queue": {"in_flight",
"gap_s", "wait_max_s"}}`; `PUT` an admin's; `GET` also lists the kept power-on requests —
the PDU's address for admins only —, `power_store_unreadable` and, for admins, the requests
under way per target); `POST` / `DELETE /mappings/<id>/bootenv/power-on` (an admin; a
deleted mapping's id too) sends a kept power-on request again now (the pinned request;
`{"use_current": true}`: the board settings' current one instead) or cancels it after checking
the board's power (`?token=` as shown) — 409 while the reset's own job still sends it;
`DELETE /bootenv/power-on/unreadable` (an admin) acknowledges a power-on store that could
not be parsed;
`DELETE /mappings/<id>/bootenv/dirty` (an admin) clears the unsaved-changes mark after a
reset. Snapshots: `GET
/bootenv/snapshots[?mapping=]`, `GET/DELETE /bootenv/snapshots/<id>`; `POST /bootenv/diff`
compares two sides (`{"snapshot"}`, `{"latest": mapping}`, `{"profile"}`, `{"default":
mapping}`, `{"vars"}`, `{"text"}`). Many boards: `POST /bootenv/apply-bulk` (`targets`,
`mappings` or a `csv` keyed by `mapping` or `serial#`). Every board operation answers
`202 {"job", "status_url", "status"}` (200 with `?wait=N` when it ended, at most 60 s);
`GET /bootenv/jobs/<id>` has its steps and `result.bootenv` (method, plan, probe, backup and
after snapshots, `verify` with the read-back's differences, `persistent`, warnings),
`.../transcript` and `.../stop` as for the console's jobs.
```bash
# provisioning: apply a text in exact mode with a token of the scope bootenv-apply
curl -X POST -H "Authorization: Bearer $TOKEN" -F file=@env.txt -F mode=exact \
  -F 'values={"serial":"A1234"}' "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
# return a board to its default environment (an operator token)
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
```

---

## Security

The UI is **password-protected by default** and binds to **127.0.0.1** by default.
Exposing it to the network requires an explicit IP choice at startup and warns when
bound without TLS. For LAN deployments, use TLS (`admin_ui.tls_*`) and per-mapping
`allowed_client_ips`. Raw TCP is plaintext — be careful on untrusted networks. A bare
`0.0.0.0`/`::` in an allow/priority list means "any client", IPv4 and IPv6 alike;
`0.0.0.0/0` is every IPv4 client and `::/0` every IPv6 one. An IPv4-mapped entry
(`::ffff:192.168.1.0/120`) matches the IPv4 addresses it maps. An entry that is no IP address
or network (a host name, a range, a comma-joined list — only a hand-edited `config.json` can
have one, every edit refuses it) is left out, which the start-up log, the mapping's start and
its edit form say; an allow-list with no usable entry at all refuses every client (before
2.9.0 it admitted everyone). A mapping's serial port is a
device path or COM name only; pyserial URL handlers (`socket://`, `rfc2217://`, `spy://`,
`loop://`, ...) are not accepted as a port.

**Per-mapping TLS:** a TLS listener (TCP server, Modbus gateway) presents its certificate and
key; with a **Client CA certificate file** (`network.tls_client_ca`) it takes only clients
whose certificate chains to a certificate in that file (mutual TLS, as stunnel `verify` or
Modbus/TCP Security clients expect) and logs each client's certificate subject; the
allow-list is still checked first. A connect-out link logs the SHA-256 fingerprint of the
server's certificate at every connect and checks it with a **CA certificate file**
(`network.tls_ca`: the certificate must chain to it and name the remote host) and/or a
**server certificate fingerprint** (`network.tls_fingerprint`; list the new one too before
a certificate change); its certificate and key are optional and presented to a server that
asks for a client certificate. **Without a CA file or a fingerprint, connect-out TLS only
encrypts:** anyone on the network path can pose as the server. A CA file is PEM (one or more
certificates) or DER, and any certificate in it is trusted, a self-signed server's own one
too. An encrypted key needs its password (**TLS key password**, `network.tls_key_password`;
`admin_ui.tls_key_password` for the admin UI, *Key password* under Settings → Admin TLS):
ser2netweb never
asks for one on the console, and without it the mapping, or the start for the admin UI's
key, fails with an error that says so. The form and the REST API load a mapping's files when
it is saved and refuse a key that is the admin UI's own; the form never shows the stored
key password, and the REST API masks it for a viewer token.
**Uploading the files in the browser** (admins): instead of copying files onto the host,
*Upload a certificate and key from this computer…* under Settings → Admin TLS takes the
admin UI's pair, sets it and serves it to new connections at once; in a mapping's form,
*Upload TLS files from this computer…* takes a certificate with its key and / or the CA
file of the field it stands next to, and puts their paths into the form's fields (they
apply when the form is applied). PEM files of at most 256 KB each (a CA file may be DER).
Before anything is kept they are loaded as ser2netweb will load them: a key that is not the
certificate's, an encrypted key without its password or a CA file without a certificate
is refused, and so is the admin UI's key for a mapping (or a mapping's for the admin UI),
also as a copy written another way or with another certificate (the public keys are
compared). They are kept in the data folder's `tls/` as `uploaded-<hash>-cert.pem` /
`-key.pem` / `-ca.pem`, each named by its own hash (an upload never replaces a key in use),
readable only by the account ser2netweb runs as, and every upload is in the
audit log (`admin_tls_upload`, `tls_upload`). Files uploaded earlier stay there until you
delete them (a configuration backup may still name them); the path fields work as before
for files that are already on the host. Where certificates can't be managed, a VPN
(WireGuard) or an stunnel in front of an untrusted network is the alternative.

**HSTS:** with admin TLS, pages and REST API answers carry `Strict-Transport-Security` with
a `max-age` of one year. A browser that trusts the certificate and reaches the UI by host
name (not by IP address, and not after clicking through a certificate warning) then uses
only https:// for that name, on every port, for that long after each visit: other plain-HTTP
or self-signed web UIs on the same name stop opening in it, and so does this one once its
TLS is switched off. **Settings → Admin TLS → HSTS max-age** (`admin_ui.hsts_max_age`, 0 to
63072000 seconds) changes it at once; 0 sends `max-age=0`, which makes browsers forget it.
Before switching TLS off, set 0 and let the users open the UI once.

**The admin UI's certificate:** Settings → *Admin TLS (HTTPS)* shows the configured certificate's
name, its other names and when it is valid (UTC), flagged when it has ended, isn't valid
yet or ends within 30 days; the start-up log has the same line (a WARNING then), for a
self-signed certificate and a CA-issued one alike. *Generate a self-signed certificate*
makes one valid for 825 days in all, from a day before now, so clients whose clock is a
little behind accept it at once (a source install without the `cryptography` package
uses the `openssl` command, whose certificate starts now). Its dates come from the
server's clock: made while that clock is wrong, the certificate looks expired or not yet
valid to clients whose clock is right, so the page warns when the clock reads earlier than
it can (see *Time synchronisation*).

**Connection limits:** on a TLS mapping, a host not in `allowed_client_ips` is closed before
the TLS handshake; a handshake must be over within 15 s, and at most 32 run at once from one
address (128 in all). More connections wait up to 15 s for one of those to end (at most 64
from one address, 256 in all), so a client's burst of reconnects is served rather than
refused. Capacity, `kick_old_user` and the "Busy" line still come after the handshake. The admin UI closes a connection that sends no complete request head within
`admin_ui.request_timeout_s` (10 s) of connecting or of its last response, whose request
body then stops coming (the body gets that time plus a second per KiB that arrives), or
whose client takes nothing of a response for that long (a console WebSocket is not
timed), and takes at most `admin_ui.max_connections` (256) connections
at once, `admin_ui.max_connections_per_ip` (64) from one address; its TLS handshake has the
same limits as a mapping's. An IPv6 client counts by its /64 network for these
per-address limits (a host can use any address of its /64). These keys are in
`config.json` only (0 = no limit); behind a reverse proxy every user has the proxy's
address, so raise the per-address limit if needed. When the process gets close to its open-file limit, new connections (to any
mapping or the UI) are refused with a log line, so serial ports, logs and the
configuration keep the files they need.

**UDP mappings:** `allowed_client_ips` is checked for every datagram, but what it checks is
the datagram's source address, which a sender on the network can forge, so for UDP it is no
authentication. Without a reply address, any allowed sender (or one forging an allowed
address) takes the device's output over with a single datagram, even on a read-only
mapping; the log notes each change of sender (at most once a minute). Set a **reply
address** to keep the output on the right host. On untrusted networks use a TCP mapping with
TLS, or a firewall.

**MQTT commands (Modbus edge mode):** writable points take values from any client the
broker lets publish to `<topic>/<point>/set` or, for Sparkplug B, to
`spBv1.0/<group>/NCMD/<node>` and `spBv1.0/<group>/DCMD/<node>/<device>`. ser2netweb does not
authenticate these clients itself, and `allowed_client_ips` covers only the Modbus/TCP port,
so the broker's access rules (ACLs) are the authorization: let only the clients that must
switch outputs publish to the command topics, and connect to the broker with TLS and a
username/password. **Read-only** refuses every write. The dashboard marks a mapping that
takes MQTT writes with **CMD**, and with **CMD ⚠** (plus a warning in its log at start)
when its broker connection has no TLS or no username. The same holds for a serial mapping
that writes `<topic>/tx` to the device (**CMD** too). A Mosquitto `acl_file` for the base
topic `plant/line3`, for example:
```
user ser2netweb
topic readwrite plant/line3/#
user scada
topic write plant/line3/+/set
topic read plant/line3/#
user historian
topic read plant/line3/#
```

**Open access (optional):** for trusted networks only, an admin can untick "Require
login" under **Settings → Web UI access** and give visitors a role (`viewer` read-only /
`operator` / `admin`). Signing in still works (you get your own role), RBAC and CSRF
apply unchanged, and the **REST API always needs its token**. Open access is honoured
only when the UI is reached by **IP address, `localhost` or this machine's own name** —
requests via any other host name (e.g. a malicious page doing DNS rebinding) are sent to
the login page. Behind a reverse proxy, the proxy must pass the original name in
`X-Forwarded-Host` (otherwise keep login on). **Other LAN-cluster nodes** are only shown
and managed after signing in, and open consoles are closed when access is revoked or the
role changes. While it is on, the UI shows a warning and startup logs it.

**Sign-in notice (optional):** **Settings → Web UI access → Sign-in notice** sets a text the
sign-in and first-run setup pages show before anyone signs in — a privacy notice, or the
system-use notification that IEC 62443 (SR 1.12) and NIST SP 800-53 (AC-8) ask for — plus an
optional http(s) link to the full text. It is plain text (line breaks kept, at most 2000
characters, never HTML; `admin_ui.login_notice`, `admin_ui.login_notice_url`); with open
access, visitors who don't sign in find it under *Notice* in the top bar. Changes are
audited (`login_notice_set`). None is set by default.

**Requests from other sites:** a change (any POST, PUT, PATCH or DELETE of the web UI) is
refused with 403 when the browser says a page of another site sent it: `Sec-Fetch-Site`
other than `same-origin` (or `none`: typed into the address bar), or an `Origin` that isn't
the address the UI was reached by —
another port of the same host and a sibling subdomain count as other sites. This comes on
top of the CSRF token, which is new after every sign-in and sign-out and lasts as long as
the session. Behind a reverse proxy, the proxy must pass the address the browser uses as
`Host` or `X-Forwarded-Host`, port included, or that address must be the public URL
(Settings → Reverse proxy); all.log names the refused `Origin` and the address the UI saw.
Scripts that send no `Origin` header, the REST API and cluster peers are not affected.

**Behind a reverse proxy:** the console and hex-view WebSockets are checked the same way: a
browser's handshake is accepted when it says it comes from this UI's own page
(`Sec-Fetch-Site: same-origin`, sent over HTTPS) or when its `Origin` is the address in
`Host`, `X-Forwarded-Host` or `Forwarded: host=`, port included, or the public URL. So a
proxy must pass the browser's address on — nginx `proxy_set_header Host $http_host;`,
Apache `ProxyPreserveHost On`, IIS ARR `preserveHostHeader` (Caddy and Traefik do it by
default) — and pass WebSocket upgrades through; over plain HTTP (but to `localhost`)
browsers send no `Sec-Fetch-Site`, so there the address is all that counts. all.log names a refused
`Origin` once a minute, with the addresses the UI saw. **Settings → Reverse proxy** has
the rest: the **public URL** (the address users open; its origin counts as the UI's own,
a blank SSO redirect URI is made from it, notifications link to it, and a path in it —
`https://gw.example.com/ser2netweb` — serves the UI under that path too, with cookies of its
own there, while `/` keeps working directly), the **trusted proxies** (only from them are
`X-Forwarded-For` and `X-Forwarded-Proto` believed — none by default; up to 2.8.1 every
connection from `127.0.0.1` / `::1` was believed) and HSTS through the proxy (off by
default). The cookies are Secure whenever the browser used HTTPS, also through a TLS proxy
that sends `X-Forwarded-Proto: https`. `SER2NETWEB_PUBLIC_URL` / `SER2NETWEB_TRUSTED_PROXIES` set
them for one run instead; `FORWARDED_ALLOW_IPS` still works. Examples for nginx, Apache,
Caddy, Traefik and IIS, and what all.log says when something is missing:
[docs/REVERSE-PROXY.md](REVERSE-PROXY.md).

**Passwords** of local accounts are stored as scrypt hashes (N=2^14, r=8, p=5, OWASP's
minimum; the hash names its cost, so the cost can be raised later). A hash made by 2.8.1 or
older keeps working and is renewed with today's cost at that account's next sign-in (its
sessions stay; `config.json` is saved and kept in `backups/`, as every save). Passwords are
compared as Unicode NFKC: a letter with its accent as one character or two (text pasted
from macOS or a PDF), a no-break space and a space, full-width forms are the same password.
A directory (LDAP) gets the password exactly as typed. **Going back to 2.8.1 or older:**
those versions can't read the hashes 2.9 makes, so an account that signed in, or got a
password, under 2.9 can't sign in there: give it a new password with `ser2netweb --set-password NAME` (2.8.1), or, on
2.8.0 and older, which have no such command, put back a `config.json` from `backups/` made
before the upgrade.

**Sessions:** a page opened without a session goes to the sign-in page and, after the
sign-in, back to that page (`/login?next=<page>`); `/metrics` does that for a browser and
answers `401` to a scraper. Logging out ends that session on the server (a copy of the
cookie stops working too). Under **Settings → Users** an admin can sign a user out everywhere or set a
local user's new password (which signs them out as well); everyone can *Sign out my other
sessions*. **Settings → Web UI access → Sign out everyone** makes a new session key and
ends every session at once (the admin who clicks it is signed in again in that browser) —
use it when a copy of
`config.json` or a backup may have leaked (downloaded backups leave the key out). While
LDAP or OIDC is switched off, its accounts' sessions don't count. Browsers keep cookies per
host name, not per port, so on a port other than 8080 the UI's cookies carry a tag of the
port (`ser2net_session_1a2b3c4d`), and over HTTPS the `__Host-` prefix: instances reached
under one host name on different ports (side by side, containers, SSH tunnels to
`localhost`, the fleet view's *Open* link to a peer on the same address) keep their own
sign-ins, and an `http://` address still works after an `https://` one of the same name.
Sign-ins from before 2.9 carry over.

**Failed sign-ins** are limited to 8 per address in 5 minutes (an IPv6 address counts by
its /64; behind a reverse proxy, each client's own address once the proxy is a trusted
proxy, else the proxy's, shared by all) and to 10 per user
name in 15 minutes, from any address and letter case aside; past either limit that address
or that name gets HTTP 429 until its oldest failures are older than that — nothing is locked
for good, and with LDAP the directory is asked no more often, which keeps such attempts
below its own lock-out. A wrong current password in *Change your password* counts under the
account's name too, and is logged and recorded in the audit log (`password_change_failed`).
Password checks run two at a time and directory sign-ins four; while many wait already, a
sign-in gets HTTP 429 (*Too many sign-ins at the same time*) without being tried. A name
without a local account takes as long to refuse as a wrong password. all.log has a line for
each failed sign-in, and the audit log records them; a user name that is no account's is
recorded as `(unknown user)`, never as typed (it may be a password typed into the wrong
field). Past 20
failed sign-ins in 10 minutes the audit log only counts them and sums them up in one record
at the end of those 10 minutes, so a flood of attempts can't push the other records out.
Opening a mapping's console or hex view is recorded once per account (with open access: per
address), mapping and kind in 5 minutes, and at most 50 such records in 10 minutes, summed up
the same way (all.log keeps a line for every one). At most 4 consoles and hex views (together)
are open per account (with open access: per address) and mapping, 16 per mapping and 64 in
all; one that takes nothing for 30 s while its traffic is being dropped is closed. The
console's WebSocket says why it closed (the page shows it): `1013` too many open, `4001` the
mapping stopped or restarted (the page connects again), `4002` signed out or the access
changed, `4003` took nothing for 30 s, `4004` the mapping was deleted, `1008` refused at
the start (no session, or a page of another site). Closing a console that wrote to the
device is recorded too (`console_close`, with the number of bytes, never what was typed). A
failed SSO sign-in (the identity provider refused it, its answer didn't check out, or the
groups give no role) is recorded as `oidc_login_failed` with a short reason and notified like
a failed local or LDAP sign-in, within the same limit. A REST API request refused for its token
(none, a wrong or an expired one) is recorded as `api_auth_failed` once per address a minute
(the next record says how many there were), at most 20 in 10 minutes. A request refused before
it reaches the page (no session, a failed CSRF check, a WebSocket without a session) gets an
all.log line once per address and answer a minute, the next one saying how many more there
were; a WebSocket from another site one line a minute in all. These records and the
console limits count an address as it is; the connection, handshake and sign-in limits
count an IPv6 /64 as one address. Line breaks and other control characters in names (a mapping name,
a user name from the directory) are written as spaces in all.log, stdout, the mapping logs,
the audit log and notification titles, so they can't start a line of their own.
Names over 256 characters aren't tried. Request bodies are limited too: the sign-in,
two-factor, setup and sign-out forms to 64 KB, a configuration import (form or REST API) to
16 MB, a cluster node's request to 1 MB and everything else (forms, the REST API) to 2 MB; a
larger one gets HTTP 413.

**LDAP / OIDC groups → roles:** a group setting (admin / operator / viewer group) names one
group and matches only its whole name, never a part of it. For LDAP that is the group's
name (its CN, e.g. `ser2netweb-admins`), the start of its DN (`cn=ser2netweb-admins,ou=groups`)
or its full DN; for OIDC the value as the provider sends it, or its last part
(`ser2netweb-admins` matches Keycloak's `/team/ser2netweb-admins` and `CORP\ser2netweb-admins`).
Letter case doesn't matter, Turkish İ/I/ı/i included (`Bilgi İşlem` = `BİLGİ İŞLEM`). A
setting that is only part of a group's name (`admins` for `ser2netweb-admins`, or just an OU of
its DN) gives no role: all.log names the setting and the group in a WARNING at that user's
sign-in, and Settings shows it until you save that section. If your only admins came from
such a group, sign in with a local admin created by `ser2netweb --set-password NAME` (see
below) and correct the setting. When a directory user's groups give no role any more,
their next sign-in also ends the sessions they still had. AD direct bind with
`{username}@corp.local` or `CORP\{username}` finds the account by userPrincipalName /
sAMAccountName under the user search base (blank: its whole domain) to read its groups;
*Also count nested groups* (AD only) adds the groups a user is in through other groups.

**LDAP / OIDC accounts:** someone who signs in through the directory (LDAP) or the identity
provider (OIDC) for the first time gets an account here without a password; its role is
worked out from their groups at every sign-in — also when that takes the last admin role
away (all.log then warns; `ser2netweb --set-password NAME` makes a local admin). Local accounts
come first: an LDAP/OIDC sign-in under the name of a local account (letter case aside) is
refused and written to all.log and the audit log (`ldap_login_denied` /
`oidc_login_denied`); it never takes over the local account, turns it into an SSO account or
demotes it. To move someone from a local account to SSO, delete the local account first
(another admin must remain). The same holds between LDAP and OIDC: a sign-in under the name
of an account of the other method is refused (the two may be different people); delete that
account to move the person. Like directories, ser2netweb ignores letter case in LDAP names
(Turkish İ/ı too): `hkilic`, `Hkilic` and `HKILIC` are one account; the accounts earlier
versions made for each spelling merge at that person's next sign-in (the other spellings'
sessions end), and *Sign out* and *Delete* cover all of them. OIDC names are compared
exactly. A new local account's name can't differ from an existing one only in letter case.
An LDAP/OIDC name can be any printable text (`CORP\jdoe`, `jdoe@corp.local`, names with `/`
or `#`; such accounts can be signed out and deleted in the Users panel too); a sign-in under
a name with control or invisible characters, longer than 255 characters or in parentheses is
refused (all.log says why).

**Unused LDAP / OIDC accounts:** **Settings → Users** shows each account's last sign-in
(from the audit log and the sign-ins since; not written to config.json). Removing unused
LDAP/OIDC accounts is **off by default**: an account that stops signing in stays until you
delete it. To turn it on, set *Remove LDAP / OIDC accounts not signed in for (days)* in the
same place (`external_users_expire_days`: 30–3650 days; 0 = off): LDAP/OIDC accounts not
signed in for that long are then removed at once, at start-up and every hour, each written
to all.log and the audit log (`user_expired`). Admins, local accounts and the last remaining
accounts are never removed, and an account without any sign-in in the audit log only when
the log goes back that far for its kind of sign-in. Deleting (or removing) an LDAP/OIDC
account ends its sessions at once, but access is up to the directory: while a mapped group
or the default role still applies, the person's next sign-in makes a new account.

**OIDC (SSO):** the code request carries PKCE (S256). Every address the provider's discovery
document gives (authorization, token, JWKS) and every redirect on the way must be https://
(http:// only to this machine's loopback address): if a Keycloak behind a TLS-terminating
proxy announces http:// addresses, SSO sign-in is refused and all.log says why (fix
Keycloak's proxy / frontend URL settings), because the client secret, the code and the
signing keys would travel in clear text. When the provider sends the user back with an error
instead of a code (e.g. the user is not assigned to the application: `access_denied`), the
error and its description go to all.log and the user sees a message for that error code;
the token endpoint's error answers are logged too. An e-mail address the provider calls
unverified (`email_verified: false`) is never used as the user name. If the discovery
document names another issuer than the configured one, all.log warns once. The id_token's
times (iat / nbf / exp) are accepted with up to 2 minutes of clock difference: keep the
clocks of this server and of the provider synchronised (NTP); when a token is refused for its
times, all.log says how many seconds this server's clock is behind or ahead of the
provider's.

**SSO redirect URI:** **Settings → Single sign-on (OIDC)** shows the redirect URI to register
at the provider: the *Redirect URI* you set or, while it is blank, the one made from the
page's request, or from the public URL when one is set (Settings → Reverse proxy:
`<public URL>/auth/oidc/callback`); from the request: `X-Forwarded-Proto` or the request's
scheme, `X-Forwarded-Host` or `Host` (of a list, the first), then `/auth/oidc/callback`;
`Forwarded` and `X-Forwarded-Port` are not read, so the address
working installs registered stays the same. When it is http:// for a host other than
loopback, or differs from the browser's address (a reverse proxy in between changed the
address), the page warns and shows the value for the browser's address: enter that as
*Redirect URI*. Every SSO sign-in start writes the redirect URI it sends to all.log.

**LDAP over TLS (LDAPS / StartTLS):** the directory server's certificate is checked. It
must come from a CA the system trusts (Linux / Docker: its CA bundle; Windows: its
certificate store, where a domain member usually has the AD CA already) and name the host
in the server URI: use the name the certificate was issued for (`ldaps://dc01.corp.local`;
an IP address only if the certificate lists it). For your own CA (Active Directory
Certificate Services) or a self-signed certificate, set **Settings → LDAP / Active
Directory → CA certificate file** to that CA's certificate, PEM or DER as Windows exports
it, by its full path (Docker: put it in the `/data` volume and enter `/data/corp-ca.pem`;
unlike the TLS files of a mapping, a relative path is not looked up in the data folder);
then only the certificates in that file are trusted. A refused certificate
is logged in all.log with the reason and what to set, and Settings shows it; nothing is
sent over that connection. *Don't check the server certificate* turns the check off, which
is insecure — anyone on the network between ser2netweb and the directory could read the
passwords and sign in as anyone; Settings and the start-up log warn while it is off, and
while passwords go unencrypted (`ldap://` without StartTLS). Over TLS ser2netweb doesn't
follow a referral to another server (that server's certificate would go unchecked): point
the URI at a server that holds the users and their groups. **After upgrading from 2.8.0
or older**, LDAP sign-in stops if the certificate isn't trusted: set the CA certificate file
(local accounts keep working; without a local admin, create one with
`ser2netweb --set-password NAME`).

**Two-factor sign-in (TOTP):** off unless an account turns it on. A local account sets it
up under **Settings → Two-factor sign-in**: it adds the key shown there to an authenticator
app (Google or Microsoft Authenticator, Aegis, FreeOTP, KeePassXC, … — typed in, or the
`otpauth://` link pasted or turned into a QR code with any QR maker; ser2netweb adds no
dependency for it) and confirms with a code and its password. From then on, signing in takes
the password and the app's 6-digit code (turning it on ends the account's other sessions).
A code is accepted for its 30-second step and one step either side (a clock a little off),
and only once; wrong codes count against the address together with wrong passwords, and five
for one account in 5 minutes block it for a while. The codes follow the clock: keep the
server's time right (NTP). Turning it off takes the password and a code. **Lost authenticator:** an
admin turns it off for that account under **Settings → Users** (*Turn off 2FA*, which signs
it out); for the only admin, `ser2netweb --set-password NAME` on the server sets a new password
and turns it off (see below). LDAP and OIDC accounts get a second factor from the directory
or the identity provider: MFA is available today through OIDC with an IdP that enforces it
(Keycloak, Entra ID, Google, …) or an authenticating reverse proxy in front of the UI. The
REST API tokens, the cluster key and open access are not affected. The secret is kept in
`config.json` (`users[].totp_secret`, only while it is on); 2.8 and older drop it, and the
account then signs in with its password alone.

**Lost password, locked out, no browser (account recovery):**
`ser2netweb --set-password NAME` sets a new password for the local account `NAME` (asked
twice on the terminal; piped, the first line of stdin), turns its two-factor sign-in off
(for a lost authenticator) and signs that account out everywhere. A name that doesn't exist yet is created as an **admin** — the way back in
when the only admin is an LDAP/OIDC account and the directory is unreachable.
`ser2netweb --sign-out-all` ends every web UI session. Both work with ser2netweb stopped or
running: a running instance applies the change at once, no restart needed. Nothing else
in the configuration changes, the previous `config.json` stays in `backups/`, the audit
log records it, and nothing secret is printed or logged. Use the same `--data-dir` as the
service and run it as the account ser2netweb runs as (as root, it switches to the data
directory's owner by itself):

| Install | Command |
|---|---|
| source / Linux binary (systemd) | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --data-dir /opt/ser2netweb/data --set-password admin` (binary with `ser2netweb-standalone.service`: `sudo -u ser2netweb /usr/local/bin/ser2netweb --data-dir /var/lib/ser2netweb --set-password admin`; started by hand: `./ser2netweb-linux-x64 --set-password admin`; a 2.9.x install not moved over yet: the same with `ser2net`) |
| Windows (elevated prompt, also while the service runs) | `ser2netweb-windows-x64.exe --data-dir C:\ProgramData\ser2netweb --set-password admin` (the service's data directory: `sc qc ser2netweb` shows it) |
| an instance of `ser2netweb@.service` | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --no-bootstrap --data-dir /var/lib/ser2netweb/<name> --set-password admin` |
| Docker | `docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin` (the container's name; 2.9.x's compose file named it `ser2net`) |

**First admin without the browser:** run `ser2netweb --set-password admin` before the first
start (a source install under systemd: after the service's first start, which makes its
`data/`; it creates `config.json`; the UI then listens on `127.0.0.1:8080` unless
`--reconfigure` or `SER2NETWEB_BIND_IP` says otherwise), or — Docker — point
`SER2NETWEB_ADMIN_PASSWORD_FILE` at a file (a Docker secret) holding the password, with
`SER2NETWEB_ADMIN_USER` for the name (default `admin`). The variable is used only while there
is no account at all; later starts ignore it.

### LAN cluster

- **Signed requests:** every request between nodes is signed with (a key derived from)
  the cluster key — method, path, body, both nodes' ids, a time and a one-time nonce —
  and so is every reply. Between such nodes the key itself is never sent, a captured
  request can't be sent again (to that node or another), and a reply can't be altered. The nodes' clocks need not
  agree: a node learns each peer's clock from its signed beacons and replies. Refused
  requests are logged once per address and change (`cluster: refused …`) and recorded in the
  audit log (`cluster_auth_failed`).
- **Who acted:** a remote start/stop/restart or edit is recorded in the audit log of both
  nodes: on the node the browser is signed in to under the user's name, and on the node it
  changed as `cluster-peer:NODE/USER` — the sending node's name (its instance name, else its
  host name; without spaces or `/`) and its user, as that node states it in the signed request (a claim of a node with the cluster key, not an
  account of the changed node). A request from a node running 2.8.1 or older stays
  `cluster-peer`.
- **Older nodes (legacy authentication):** nodes running 2.8.0 or older only know the raw
  key, sent in every request. While *Legacy authentication* is ticked (Settings → LAN
  cluster; on by default, so a rolling upgrade doesn't split the fleet) a node accepts it and
  uses it with exactly those nodes: ones whose beacon says they are older (at the address the
  beacon advertises), and manual peers that refuse a signed request the way older releases do
  (never one that has answered a signed request). An older node that advertises no LAN
  address (no default route: its beacon says 127.0.0.1) is only managed from other nodes once
  it is added there as a manual peer; the fleet view says so. The fleet view tags these nodes
  **unsigned key** and lists them in a banner. **Once every node is upgraded, untick it on
  every node.**
- **The key:** anyone on the network can try to guess a weak key offline from the beacons,
  and the key lets a node start, stop and change the mappings of every other node: use at
  least 16 random characters (*Generate a new key and save* makes one, shown once). The
  Settings page never shows the stored key; a blank field keeps it.
- **Changing the key:** *planned* — on each node enter the new key (or generate it on one and
  copy it) with *keep accepting the current one for 7 days* ticked; nodes not changed yet keep
  working, and the fleet view tags them **previous key**. When every node has it, tick *Stop
  accepting the previous key now* on each. *Leaked* — untick *keep accepting*, so the old key is
  refused at once, and change it on every node; until then the fleet view shows **cluster key
  rejected** for the nodes not changed yet, and a banner lists the nodes that broadcast with a
  different key. *Find other nodes automatically (UDP broadcast)* can be switched off where
  only manual peers are used.

### Upgrading a cluster

- **Upgrade every node, then edit across nodes.** A node edits another node's mapping with
  its own form, so a setting one of the two versions doesn't have can't be edited that way.
  From 2.9.0 on the fleet view tags a peer running an **older version** or a **newer
  version**, a banner lists the versions while they differ, the edit form of such a peer says
  so and leaves out the settings an older peer doesn't keep, and a peer is offered only what
  its version can do (before 2.6.0: view only; 2.6.0: start, stop and restart, no edit;
  before 3.4.0: no live and default settings, its changes are saved at once and it gets no
  *Save as default* or *Back to default*).
- **A node before 3.4.0 editing a 3.4 node:** its remote edit, start, stop or restart of a
  3.4 node's mapping is live on that node: the older node says "saved", but the change is
  lost when the 3.4 node restarts unless someone saves it as default there (its dashboard,
  or the fleet view of a 3.4 node). Upgrade the older nodes first.
- **Edits from older nodes:** a 2.9.0 node keeps every setting an older node's form can't
  send, for example the MQTT client ID (no field before 2.9.0), the USB identity and the
  Modbus points' `writable` (before 2.8.0), RS-485 (2.6.1 / 2.6.2), and this release's
  settings (the no-data alarm, MQTT TLS, the points' options, the unit map …). Editing an older node, it sends that node's own
  trace path back unchanged and the settings its form leaves out for a Modbus gateway
  (banner, close-on string, client buffer).
- **Released versions don't change:** an edit **from** a node before 2.9.0 **to** another
  node before 2.9.0 loses what it always lost (every such edit clears the MQTT client ID; a
  2.7 node's edit clears the `writable` flags of a 2.8 node's Modbus points). Upgrade those
  nodes first, or edit their mappings on the node itself until then.
- **Order:** upgrade the nodes one at a time; with *Legacy authentication* on (the default)
  nodes running 2.8.0 or older keep working until the last one is upgraded; then untick it on
  every node (see LAN cluster above).

---

## Run as a service

- **Docker:** official `Dockerfile` + `docker-compose.yml` (see above and
  [`docs/DOCKER.md`](DOCKER.md)) — `restart: unless-stopped`, `init: true` and
  `stop_grace_period: 180s` (a stop reaches ser2netweb, which finishes within that: usually
  in seconds, longer only while a bootloader job saves or power-on requests of webhook
  resets wait — [Bootloader environment](#bootloader-environment)), `/data` volume. A plain
  `docker run` needs `--restart unless-stopped --init --stop-timeout 180` for that (an
  existing container: `docker update --restart unless-stopped ser2netweb`).
- **Linux (systemd):** three units — `ser2netweb.service` (a source checkout),
  `ser2netweb-standalone.service` (the Linux binary) and the template `ser2netweb@.service`
  (several instances). All run ser2netweb as a dedicated unprivileged user (`ser2netweb`, in
  the `dialout` group for the serial ports), restart it 3 s after a failure and sandbox it
  (read-only system, own `/tmp`, a system call filter). **Do not run it as root.**
  `systemctl reload ser2netweb` (or `ser2netweb@<name>`) reads `config.json` again (see
  Configuration & state files). Up to 2.9.x the units, the user and the folders were called
  `ser2net` (`ser2net.service`, `/opt/ser2net`, `/var/lib/ser2net`), as the classic ser2net
  daemon's package names its own: *Upgrading from 2.9.x* below moves such an install over.
  On Arch, Manjaro and EndeavourOS the serial group is `uucp` and there is no `dialout`
  group (the unit would fail with `status=216/GROUP`): set it with
  `systemctl edit ser2netweb` (`[Service]`, `SupplementaryGroups=`, then
  `SupplementaryGroups=uucp`; `ser2netweb.service`'s comment has it). `ser2netweb-install.sh`
  stops on such a system (it needs a `dialout` group): install the binary by hand there.
  When a port doesn't open: [`docs/LINUX-SERIAL.md`](LINUX-SERIAL.md).
  - *Source checkout* in `/opt/ser2netweb`: `packaging/systemd/ser2netweb.service`.
    ```bash
    sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo git clone https://github.com/haliskilic/ser2netweb.git /opt/ser2netweb
    sudo cp /opt/ser2netweb/systemd/ser2netweb.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
    The first start makes `data/` and `lib/` for the `ser2netweb` user and installs the
    bundled dependencies into `lib/` (offline). It needs Python 3.10 or newer as
    `/usr/bin/python3`: on RHEL / AlmaLinux / Rocky 8 and 9 and Debian 11 point
    `ExecStart=` at a newer interpreter (RHEL: `dnf install python3.11`, then
    `/usr/bin/python3.11`) or use the binary.
  - *Standalone binary*: `ser2netweb-standalone.service` (attached to every release, and in
    `packaging/systemd/`), installed as `ser2netweb.service`; its data is in `/var/lib/ser2netweb`,
    which systemd makes. `ser2netweb-install.sh` (attached to every release too) does it all:
    download `ser2netweb-linux-x64` (or `-arm64`), `ser2netweb-standalone.service`,
    `ser2netweb-install.sh` and `SHA256SUMS` into one folder, then
    ```bash
    sudo sh ser2netweb-install.sh                         # the web UI on 127.0.0.1:8080
    sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080   # or on the network (use TLS there)
    ```
    It checks the files against `SHA256SUMS` and that the binary runs on this machine,
    creates the `ser2netweb` user and `/var/lib/ser2netweb`, installs the binary as
    `/usr/local/bin/ser2netweb` and the unit as `/etc/systemd/system/ser2netweb.service`,
    enables and starts the service and waits until it answers. With it come the units of the
    updater, which installs a new release an admin chooses in Settings → *Updates*
    (*Updates*, *Linux binary: the updater*; `--no-self-update` leaves them out). Run it again
    with a newer release to upgrade (the data stays); `--uninstall` removes the service, the
    updater and the binary (the data and the user stay). It won't hide another
    `ser2netweb.service` (a package's, a
    source install in `/opt/ser2netweb`) unless you stop that one and pass
    `--replace-unit`; where `/tmp` is mounted `noexec` it has the binary unpack itself in
    `/var/cache/ser2netweb` instead (a drop-in). `--root DIR` only stages the files under DIR.
    The same by hand:
    ```bash
    sudo install -m 0755 ser2netweb-linux-x64 /usr/local/bin/ser2netweb
    sudo useradd --system --user-group --home-dir /var/lib/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo cp ser2netweb-standalone.service /etc/systemd/system/ser2netweb.service
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
  - *The `.deb` / `.rpm` package* (*Linux packages*): the binary's unit as
    `/usr/lib/systemd/system/ser2netweb.service` with `/usr/bin/ser2netweb`, the account and
    `/var/lib/ser2netweb` are installed with it; `sudo systemctl enable --now ser2netweb`
    starts it. What follows (`systemctl edit`, `sudo -u ser2netweb …`) applies to it as well.
  - The web UI listens on `127.0.0.1:8080` until you say otherwise. To reach it from the
    network, run `sudo systemctl edit ser2netweb`, add the lines below (use TLS on a network
    address, see Security) and `sudo systemctl restart ser2netweb`:
    ```ini
    [Service]
    Environment=SER2NETWEB_BIND_IP=0.0.0.0 SER2NETWEB_PORT=8080
    ```
    Set the first password in the browser, or with `--set-password` (the table under
    Security). Run such commands as the `ser2netweb` user (`sudo -u ser2netweb …`): the
    account commands (`--set-password`, `--sign-out-all`, `--reload`) switch to the data
    directory's owner by themselves when run as root, but a start or `--reconfigure` as
    root would leave files the service can't read. Logs:
    `journalctl -u ser2netweb` and `all.log` in the data directory.
  - Several instances: the template `packaging/systemd/ser2netweb@.service` (below).
  - Optional: the drop-in `packaging/systemd/ser2netweb.service.d/notify.conf` (`Type=notify`,
    `WatchdogSec=120`) makes systemd count ser2netweb as started only once its mappings run
    and its UI listens (or tries again to), and restart it when its event loop stops
    answering. Neither unit nor `ser2netweb-install.sh` installs it, and it is not a release
    file (take it from the source tree):
    ```bash
    sudo mkdir -p /etc/systemd/system/ser2netweb.service.d
    sudo cp packaging/systemd/ser2netweb.service.d/notify.conf /etc/systemd/system/ser2netweb.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart ser2netweb
    ```
    (an instance: `ser2netweb@.service.d`). Remove it before going back to a version before
    2.9.0, which never reports ready.
- **Windows:** nothing else needed. From an elevated ("Run as administrator") prompt:
  ```bat
  ser2netweb-windows-x64.exe --install-service
  ```
  The exe copies itself to `C:\Program Files\ser2netweb\` (admin-only, so a standard user
  can't replace the file the service runs as SYSTEM) and keeps its data in
  `C:\ProgramData\ser2netweb\` (both writable by SYSTEM and Administrators only). The
  service, `ser2netweb`, starts at boot, needs no signed-in user
  (LocalSystem) and restarts 5 s after it crashes or exits with an error; the console asks
  once for the UI address. Remove it with `--uninstall-service` (the data folder is kept,
  with the configuration, backups, logs, audit log and traces: delete it to remove those);
  run several instances via `--service-name`. Stop/start: `sc stop ser2netweb` /
  `sc start ser2netweb` or *Services* (services.msc). Re-running `--install-service` from a
  newer exe upgrades it in place and keeps the data directory the service uses. Over 2.x's
  service (called `ser2net`, in `C:\Program Files\ser2net\` and `C:\ProgramData\ser2net\`)
  the same command moves it over: it stops it, installs `ser2netweb` (moving the data to
  `C:\ProgramData\ser2netweb\` when it was in 2.x's default place), deletes the old service
  once the new one runs and puts it all back if it doesn't; the old firewall rule then
  needs replacing (docs/WINDOWS.md, *Upgrading from 2.x*). The service is *Running* once
  its UI listens (*Starting* until then), so
  `--install-service` reports a service that stops while it starts (with its exit code and
  where to look) instead of success. **[`docs/WINDOWS.md`](WINDOWS.md)** covers the
  firewall rule you need to reach it from other hosts, changing the address, upgrading and
  the SmartScreen warning on unsigned builds. Use the service for production: a console
  window can be closed or signed out of. A click into a console window (QuickEdit) pauses
  its output until Esc or Enter; ser2netweb keeps forwarding meanwhile, only the console's
  lines wait (and past a limit are dropped and counted; `all.log` has them all).
- **Start order:** the admin UI comes first. Its TLS pair must load, or the start stops
  (with the reason in `all.log`) before any serial port is opened, so a restart policy
  can't reset DTR-sensitive boards in a loop. Its port is taken before the mappings start:
  a mapping on the UI's address and port shows `error` instead of keeping the UI out. When
  the UI's own address can't be used (another program has the port, or the IP is not
  assigned yet at boot), the mappings start anyway and the UI tries again, at most 30 s
  apart (`all.log` says so). A mapping can't be saved on the UI's TCP address and port, nor
  a UDP one on the cluster's discovery port while discovery is on (form, REST API, cluster,
  import; a copy's port skips them).
- **A stuck event loop is restarted.** All mappings and the web UI run on one event loop.
  When a call blocks it, ser2netweb writes every thread's stack to `hang.log` in the data
  directory and exits (code 70) after 90 s, so the restart policy (Docker, systemd, the
  Windows service) starts it again; the next start keeps the file as `hang.log.1` and says
  so in `all.log`. `SER2NETWEB_LOOP_WATCHDOG=<seconds>` changes the limit, `0` switches it
  off. 90 s is far above what a busy instance needs to get back to its loop (about a
  second), and a machine that slept or a container that was paused is not counted.
  `/metrics` has the loop's lag (`ser2net_event_loop_lag_seconds`). `/healthz` answers
  `ok` while the loop runs and is only a liveness check: Docker marks a container that
  stops answering *unhealthy* but restarts nothing for it; under Kubernetes use it as a
  liveness probe with room for a busy moment, e.g.
  `livenessProbe: {httpGet: {path: /healthz, port: 8080}, periodSeconds: 30,
  timeoutSeconds: 5, failureThreshold: 4}` (add `scheme: HTTPS` with TLS).
- **Many mappings:** a running mapping keeps about three files open (its serial port, its
  listener and its log), plus one per connected client. At start ser2netweb raises its soft
  open-file limit toward the hard limit (at most 65536) and logs the result (`open files:
  …`); the systemd unit sets `LimitNOFILE=65536`, and a low hard limit in Docker is raised
  with `--ulimit nofile=65536`. The start-up log warns when the configured mappings need
  close to the limit.
- **Many connections on Windows:** the event loop ser2netweb uses there (`select()`) watches at
  most 512 sockets (listeners, clients, the UI's connections). Near that, new connections
  are refused with a log line, and the service keeps running. The environment variable
  `SER2NETWEB_WINDOWS_LOOP=proactor` (for the service: a system environment variable) switches
  to the proactor loop, which has no such limit; it is new, so test serial timing (e.g.
  Modbus RTU) with it before relying on it. The start-up log names the loop in use.
- **Serial writes on Windows** wait for the device, as on Linux: at most 8 KiB per port are
  handed to the driver at a time, so a fast network sender is slowed to the serial line's
  speed instead of filling the driver's queue. A port with no traffic for a second is
  polled every 10 ms instead of every 0.5 ms, and at once again every 0.5 ms when data comes
  or goes (a reply after a request is not delayed). Should a serial driver misbehave with this,
  `SER2NETWEB_WINDOWS_SERIAL=pyserial` (for the service: a system environment variable) goes
  back to how pyserial writes (no pacing); please report the adapter and driver.

### Upgrading from 2.9.x

The units, the user and the folders have new names; the data
stays as it is (the Prometheus metric names, `config.json` and the cluster protocol are
unchanged too). Leave the classic ser2net daemon's `ser2net.service` alone (its package
lives in `/usr/lib/systemd/system`), and remove only what an old install of this
project put in `/etc/systemd/system`.

- *The binary installed with `ser2net-install.sh`*: download the new release's files
  (as above) and run `sudo sh ser2netweb-install.sh`. It recognises 2.9.x's
  `ser2net.service` by its content (never by its name: the classic daemon's has it too),
  stops and disables it, moves `/var/lib/ser2net` to `/var/lib/ser2netweb` for the new
  `ser2netweb` user, keeps the `--listen` address and moves your drop-ins of the old unit
  along (check them for the old names), and once the new service answers removes the old
  unit and `/usr/local/bin/ser2net` (only when it says it is 2.9.x's binary). It changes
  nothing when `/var/lib/ser2netweb` already holds data too, and a `ser2net.service` it
  doesn't recognise is left alone. The user `ser2net` stays unless you add
  `--remove-old-user`, which keeps it anyway while the classic daemon is installed or
  anything runs as it. If the new service doesn't come up, the script says how to go
  back to 2.9.x.
- *A source checkout in `/opt/ser2net` with `ser2net.service`*: either keep it as it is
  (`ser2net.py` still starts 3.x, so `sudo git -C /opt/ser2net pull` and
  `sudo systemctl restart ser2net` upgrade it under the old names), or move it over:
  ```bash
  sudo systemctl disable --now ser2net
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/data /opt/ser2netweb/lib
  sudo rm /etc/systemd/system/ser2net.service      # this checkout's unit only
  sudo cp /opt/ser2netweb/systemd/ser2netweb.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
  ```
  Drop-ins made with `systemctl edit ser2net` (a listen address, `uucp`, ports below
  1024) are in `/etc/systemd/system/ser2net.service.d/`: move them first
  (`sudo mv /etc/systemd/system/ser2net.service.d /etc/systemd/system/ser2netweb.service.d`).
- *Instances of `ser2net@.service`*, for each instance (here `line1`):
  ```bash
  sudo systemctl disable --now ser2net@line1
  sudo mkdir -p /var/lib/ser2netweb /etc/ser2netweb
  sudo mv /var/lib/ser2net/line1 /var/lib/ser2netweb/line1
  sudo mv /etc/ser2net/line1.env /etc/ser2netweb/line1.env    # if it has one
  sudo cp /opt/ser2netweb/systemd/ser2netweb@.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb@line1
  ```
  systemd hands the moved folder to the `ser2netweb` user at the first start
  (`StateDirectory=`). `/etc/ser2net/` is also the classic daemon's folder: move only
  the `<name>.env` files. Once no instance is left, `sudo rm
  /etc/systemd/system/ser2net@.service`.
- The old `ser2net` user can go once nothing runs as it any more (`sudo userdel
  ser2net`), unless the classic ser2net daemon is installed: its package may use an
  account of that name too.

### Ports below 1024

**Ports below 1024** (Modbus/TCP's 502, the web UI on 80 or 443): Linux lets only root,
or a process with the `CAP_NET_BIND_SERVICE` capability, listen on them, and both units
run ser2netweb as an unprivileged user. A mapping on such a port then fails with a hint on
the dashboard, and an admin UI port below 1024 gets a start-up warning (the web UI can't
start). To allow them, give the service that one capability with
`sudo systemctl edit ser2netweb`, then `sudo systemctl restart ser2netweb`:
```ini
[Service]
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
```
It works with the units' `NoNewPrivileges=true`; whoever may edit mappings can then
listen on any free port below 1024. `setcap cap_net_bind_service=+ep` on python3 does not
help (`NoNewPrivileges` ignores file capabilities) and would give that right to every
Python program on the machine. Or use port 1024 or above. Docker on the host network:
`SER2NETWEB_LOW_PORTS=1` ([`docs/DOCKER.md`](DOCKER.md#ports-and-networking)).

### Several instances on one machine

Each instance needs its own:

- **data directory** (`--data-dir`): a second ser2netweb on the same one stops at start. Don't
  copy a data directory to make another instance — the copy has the same cluster identity
  (the fleet view then shows a "copy of this installation" warning) and session key:
  start the new one empty and import the mappings (**Settings → Mappings export / import**).
- **web UI port:** the console picker (first start, `--reconfigure`, `--install-service`)
  tries the port it offers and, when another program (another instance) has it, says so
  and offers the next free one; a choice you type is kept. A first start without a terminal
  (a service, a container) keeps its port and logs the warning. A UI whose port is taken
  starts its mappings anyway and keeps trying the port until it is free. Without the picker:
  `SER2NETWEB_BIND_IP` + `SER2NETWEB_PORT`.
- **mapping ports and serial devices:** a TCP/UDP port and a serial device belong to one
  instance. A mapping saved while another program holds its port or device is kept, and the
  UI says why it didn't start; it is tried again, and starts once its port is free.
- **name:** **Settings → Admin interface → Name of this instance** (or
  `SER2NETWEB_NODE_NAME`) — notifications, the browser tab, the top bar and the fleet view
  then say which instance it is.
- imported mappings that publish to MQTT need **ids** of their own: a client id that is
  set, and a Sparkplug edge node id (the mapping's name when blank) — a broker drops a
  client whose id another one takes over, and two Sparkplug nodes of one id in a group
  confuse its host application.

The browser keeps each instance's sign-in apart when they are on different ports
(`http://host:8080`, `http://host:8081`); 2.8 and older shared one sign-in per host name, so
reach those under different host names (the IP address and the name) or in separate browser
profiles.

- **Windows:** `ser2netweb-windows-x64.exe --install-service --service-name line2`
  (data in `C:\ProgramData\ser2netweb\line2`) (and a firewall rule per service:
  [docs/WINDOWS.md](WINDOWS.md)).
- **Linux (systemd):** the template `packaging/systemd/ser2netweb@.service` runs one instance per
  name, with its data in `/var/lib/ser2netweb/<name>` and its address in
  `/etc/ser2netweb/<name>.env` (`SER2NETWEB_BIND_IP=0.0.0.0`, `SER2NETWEB_PORT=8081`); the
  instance name is its name in notifications. Install the unit and the bundled
  dependencies once, and the dependencies again after each upgrade (the instances start
  with `--no-bootstrap`, and their start-up log warns while `lib/` is out of date):
  ```bash
  sudo cp /opt/ser2netweb/systemd/ser2netweb@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo install -d -o ser2netweb -g ser2netweb /opt/ser2netweb/lib
  sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py        # again after each upgrade
  sudo systemctl enable --now ser2netweb@line1 ser2netweb@line2
  ```
  (2.9.x's `ser2net@.service` instances: *Upgrading from 2.9.x* under Run as a service.)
- **Docker:** one container per instance, each with its own volume, `container_name` and
  published ports (`8081:8080`), and `SER2NETWEB_NODE_NAME` (or `hostname:`) for its name
  ([docs/DOCKER.md](DOCKER.md)).

### Time synchronisation

ser2netweb takes every date from the system clock and never sets it (the systemd unit
forbids it: `ProtectClock=true`). A wrong clock puts wrong times in `all.log`, `audit.log`,
traces and backup names, can make the 15-day log trim and, with a retention period, the
deletion of old logs and backups keep or drop the wrong ones (the newest 50 backups are
chosen by name, which a clock that went back doesn't change), and makes date checks fail: sign-in sessions, two-factor
codes, SSO, and TLS certificates (MQTT, SMTP, webhooks, SSO, and a self-signed certificate
made while the clock was wrong). How long something has been running (uptime, connection
times, the cluster's peer list) is measured with a clock that no clock step changes.

**A clock set while ser2netweb runs** (by hand, by time sync catching up, by a VM host) is
noticed: every 5 seconds the system clock is compared with a clock no step changes, and a
jump of 1 second or more is written to `all.log` with its direction and size, recorded in
the audit log (`clock_step`; at most one line a minute, which says how many more there
were), marked in every running trace with a `!!` line where its times jump, counted in
`/metrics` (`ser2net_clock_steps_total`; `clock_steps` in `/api/v1/status`) and sent as the
optional **System clock stepped** notification. NTP's gradual slewing is not a step, and
neither is a resume from suspend or hibernation: the comparison clock counts the time
asleep (`CLOCK_BOOTTIME` on Linux, `CLOCK_MONOTONIC` on macOS, `GetTickCount64` on
Windows).

- **Linux:** keep `systemd-timesyncd` or `chrony` running, pointed at an NTP server the
  machine can reach; on an offline plant network a local one (a router, a domain
  controller, a GPS time server): `NTP=10.0.0.1` in `/etc/systemd/timesyncd.conf`, or
  `server 10.0.0.1 iburst` in `/etc/chrony/chrony.conf`. `timedatectl` shows whether the
  clock is synchronised.
- **Raspberry Pi and other boards without an RTC** (Pi 3/4; the Pi 5's RTC needs its
  battery): until NTP answers, the clock starts in the past. `fake-hwclock` (installed on
  Raspberry Pi OS) at least brings back the last saved time at boot; an RTC module keeps
  the real one.
- **Windows:** the Windows Time service: `w32tm /config /manualpeerlist:10.0.0.1
  /syncfromflags:manual /update`, then `w32tm /resync`; `w32tm /query /status` shows its
  source. A domain member takes its time from the domain controllers.
- **Docker:** a container uses the host's clock: synchronise the host. (Its time zone is
  separate: `TZ`, see [`docs/DOCKER.md`](DOCKER.md).)
- **Waiting for the clock at boot:** the systemd unit waits for the network, not for time
  sync, because on a network without an NTP server ser2netweb would then never start. To
  wait anyway, enable `systemd-time-wait-sync.service` and add `After=time-sync.target`
  and `Wants=time-sync.target` with `systemctl edit ser2netweb`.
- **What ser2netweb checks:** the start-up log has a WARNING when the clock reads earlier
  than the newest configuration backup, the last change to `config.json` or the making of
  this version. Settings → *Admin interface* shows the server's time (UTC, and local with
  its zone), the same warning for admins, and a note when this browser's clock and the
  server's differ by more than 2 minutes.

---

## Updates

ser2netweb looks for a new release by itself (Settings → *Updates*; `updates` in
`config.json`) and tells its admins: a banner on the dashboard with the version, a link to
its release notes and **Install** where this copy can install the release by itself, else
how to update this kind of installation; the same in Settings → *Updates*,
`GET /api/v1/updates` and, as the optional notification *New ser2netweb release*
(`update_available`), once per release. Nothing is installed without an admin's click or
command, and in the mode *Notify* nothing is downloaded before that (see *Installing a
release* below); only the mode *Automatic* installs a patch release by itself, in the
maintenance window (*Automatic installs* below). The first start of a newer version sends
the optional *ser2netweb updated* (`update_installed`).

**When and what.** The default mode, *Notify*, checks 15 to 45 minutes after a start and
then once every 24 hours (*Check every*, 1–168 hours, plus up to an hour at random, so many
nodes don't ask at once), also across restarts (the next time is kept in
`update-state.json`). *Check now* (Settings, `POST /api/v1/updates` with an admin token,
at most once a minute) checks at once; `ser2netweb --check-update` checks from the command
line (exit 0: up to date, 2: a newer release, 1: the check failed or the release was
refused), also while the mode is *Off* and while ser2netweb runs. A check asks GitHub's API
for the latest release with `User-Agent: ser2netweb` and the previous answer's ETag, and
nothing about this installation; GitHub's limit of 60 API requests an hour per address is
respected (a check that hit it waits until GitHub's time). [PRIVACY.md](PRIVACY.md#what-leaves-the-host)
lists exactly what is sent. *Off* (`"updates": {"mode": "off"}`): nothing is checked, nothing
sent, no file written. Never offered: a pre-release, a version that is not newer.

**Is it the real release?** ser2netweb has no signing key of its own; a release is trusted
through GitHub. Every release has `update-manifest.json` (each installable file's name, size
and SHA-256), which must agree with the release's `SHA256SUMS` and with the SHA-256 GitHub's
API lists for each file, and GitHub must have an attestation that `release.yml` built the
manifest for that tag (`gh attestation verify update-manifest.json -R haliskilic/ser2netweb`
checks the same, signatures included). A release whose files don't agree is *refused*:
shown as such, logged as a warning, never offered. One whose attestation is missing or names
another workflow is *not verified* (shown with the reason); when GitHub's API can't be
asked, the check says so and goes on. The patch / minor / major kind comes from the version
(3.2.0 → 3.2.1 a patch, → 3.3.0 a minor, → 4.0.0 a major release).

**Sources** (*Sources*, one per line, asked in that order; the first that answers wins):
- `github` — GitHub's releases (the default);
- `folder <path>` — a folder that holds a release: a network share (`\\server\share\ser2netweb`,
  `/mnt/share/ser2netweb`) for machines without internet access. Fill it on a machine that
  has it, with `ser2netweb --make-update-mirror DIR` (the latest release, or `--version X`):
  it downloads the manifest, `SHA256SUMS` and every installable file, checks the manifest
  against both and GitHub's attestations of each file, each file's size and SHA-256, keeps
  what is there already, writes the manifest last and removes the files of the release it
  replaces (nothing else in the folder). Run it again for the next release (a scheduled task
  or a cron job);
- `url <address>` — the same files on a web server (`https://mirror.lan/ser2netweb/`);
- `peer <node>` — another node of the LAN cluster (its ID or its name) that relays a
  release it verified (*From another cluster node* below).

A folder's or web server's files are compared with GitHub's manifest of the same release
while *Compare a folder's or web server's files with GitHub's release* is ticked (the
default): another one refuses them, GitHub out of reach leaves them *not verified* (an admin
decides). Untick it on a network without internet access: the folder is then trusted as
configured and nothing is sent to GitHub. The *Maintenance window* (days, start, length) is
when the mode *Automatic* installs a release (*Automatic installs* below).

**From another cluster node.** In a LAN cluster (Settings → *LAN cluster*, the same key on
every node), a node whose *Mode* is *Download* and that reaches GitHub, a folder or a web
server relays what it verified to the other nodes, so that machines without internet access,
or that should not each go to GitHub, update from it. Once its check has found a release, it
also downloads the files its peers need — each node tells the cluster which file of a
release its installation takes and whether it installs updates by itself — checks each
against the release's manifest (from GitHub with its attestation, as its own file) and keeps
them in `updates/relay/<version>/` in its data folder: only the newest release, at most
1 GiB, removed when a newer one comes, when the mode is no longer *Download* or the cluster is
off. On the other nodes, set the source `peer <node>` (the relaying node's ID from Settings →
*LAN cluster*, or its name). Their check asks that node for the release's manifest and
`SHA256SUMS`, and the file is downloaded from it and kept only with the manifest's size and
SHA-256. While GitHub can be reached and the comparison is ticked, the manifest must be
GitHub's, as for a folder. When GitHub can't be reached, the relaying node vouches for the
release — it took it from GitHub with its attestations, or compared a folder's with GitHub's
— and it counts as verified; a node that did not compare it (a folder with the comparison
unticked) leaves it *not verified*, for an admin's approval. Only nodes with the cluster key
can ask (their requests and the answers are signed with it); a sign-in or an API token gets
nothing. A node that asks before the relaying one has its file is told so; the relaying node
fetches it then, and the asking node checks again five minutes later. **The Linux binary
under systemd** does not take a release from another node on its word: root's installer
installs it only when one of the sources it trusts (GitHub, unless
`/etc/ser2netweb/update-trust.json` names others) has the same release, and checks the file
from the node against that source's manifest; Settings → *Updates* says so.

**Installing a release.** Where the installation can replace its own program, an admin
installs the release the check found with one click: *Install X.Y.Z…* in the dashboard's
banner or in Settings → *Updates*, `POST /api/v1/updates/install` with an admin token, or
`ser2netweb --update` on the command line.

| Installation | What installs the release | Restart |
|---|---|---|
| Windows service (`--install-service` from the exe) | the new exe as the service's installer: it stops the service, replaces the exe and starts it | by itself; the exe before comes back when the new version does not run as before |
| Linux binary with `ser2netweb-install.sh` | root's updater unit, which verifies the release once more from the sources root trusts | by itself; the binary before comes back when the new version does not run as before |
| Windows exe or Linux binary run by hand | the program file is replaced where it is (the one before stays as `<name>.previous`) | restart ser2netweb yourself |
| pip / pipx (a virtual environment, or a user's own packages) | `python -m pip install --upgrade <the verified wheel>` with the Python that runs ser2netweb; pip takes dependencies that changed from the index it is configured with | restart ser2netweb yourself; the version before is installed again when the new version does not run as before (it runs from the next restart) |
| everything else (`.deb` / `.rpm`, AUR, winget, Scoop, Chocolatey, Homebrew, snap, Docker, a distribution's package, a source checkout) | not ser2netweb: its own tool, with the command the banner shows (*Updating by hand* below) | |

Where one of the first four can't do it now (no pip, a Python the system manages or a
`--target` folder, a program folder the account can't write, the updater's units not
installed), the page says why and shows the command instead. What happens after the click:

1. **The step before.** The page lists what an installation would interrupt: a CAN bus's
   adapter lent out over USB/IP, a running capture, replay, test job or timeline recording,
   a mapping's timed capture, an uploaded mappings import that waits to be confirmed, the
   live changes not saved as default (the restart drops them). It goes on only with
   *Install anyway* (`"force": true`). It also says how many clients will be disconnected.
2. **Download and verification.** This installation's file of the release goes to
   `updates/staged/<version>/` in the data folder (in the mode *Download* it is there
   already): written under a temporary name and kept only with the size and SHA-256 the
   manifest gives. The sources are asked again at that moment, so what is installed is
   what they have now. From GitHub, the attestations of the manifest *and* of that file are
   required: one that is missing or names another workflow or tag refuses the release, and
   an API that can't be asked (out of reach, its rate limit) means "try again later", never
   "fine". A folder's, web server's or cluster node's release that could not be compared
   with GitHub (*not verified*) is installed only after an admin ticks the approval for that
   version
   (`"approve_unverified": true`); who approved it is kept in `staged.json` and in the audit
   log (`update_approve`).
3. **The hand-over.** `config.json` is kept in `backups/`, the mappings that run and the CAN
   buses that are up are noted, the audit log gets `update_install` (who, from which version
   to which), and the installer takes over. One update at a time.
4. **The new version checks itself.** At its first start it waits, at most 90 seconds, until
   the mappings and CAN buses that ran before run again and its admin UI listens, and
   reports that. A service's installer waits 120 seconds for the report: without it, or with
   "not as before", it puts the version before back and starts it (*rolled back*); a pip /
   pipx installation's new version installs the version before again itself (*pip / pipx:
   the way back* below). The page, which keeps asking while the installation runs, then
   shows *Updated to X.Y.Z* or why not, and so does the dashboard for a day; the
   notifications are *ser2netweb updated*
   (`update_installed`) and *Update failed* (`update_failed`, with the reason), the audit
   log has `update_installed` or `update_failed`.

Never installed: the version that runs or an older one, a pre-release, a release whose
files don't agree, another version than the one the check offers, a release that says it
does not update from this version by itself. A version whose installation failed is not
downloaded again by itself; an admin can try it again, and the next release is treated like
any other.

**Modes.** *Notify* (the default): check and tell; a release is downloaded when an admin
installs it. *Download*: also download and verify a release as soon as it is found, where
the installation can install it, so that installing it later takes a moment and no network.
*Automatic*: as *Download*, and a patch release this node verified itself is installed by
itself in the maintenance window; a minor or major release waits for an admin's approval
(*Automatic installs* below). *Off*: nothing.

**REST.** `GET /api/v1/updates` has `install`: `available` (and `why` not), `kind`,
`restarts`, the `state` (`idle`, `downloading`, `staged`, `installing`, `waiting-restart`,
`installed`, `failed`, `rolled-back`) with its `version`, `detail` and `progress`, what is
`staged`, and the `last` installation. This answer is for any token, so it names no folder,
address or other path: `…` stands in their place (Settings → *Updates* and `all.log` have
them). `POST /api/v1/updates/install` with `{"version": "X.Y.Z"}` (and `"force"`,
`"approve_unverified"`; an admin token) answers 202 once the installation has started, or
409: `busy` (one is under way, or `busy` lists what it would interrupt), `not_found` (not
the release that is offered), `not_installable` (`detail` says why), `approval_needed`,
`updates_off`. The REST API is 1.6.0 with the features `update-install` and `update-auto`
(`install.auto` and `POST /api/v1/updates/approve`: *Automatic installs* below).

**Command line.** `ser2netweb --update` checks, downloads, verifies and installs with the
same rules, also while the mode is *Off* and while ser2netweb runs. It asks before it
installs (`--yes`: without asking); `--version X.Y.Z` installs only that release;
`--from DIR` takes the release from a folder (a mirror on a USB stick), whatever
`config.json`'s sources are. A release that could not be verified is installed only when its
version is typed at the question, or with `--yes --version X.Y.Z`. An installer that restarts
ser2netweb is waited for and its outcome printed; exit code 0: installed, or nothing newer;
1: not installed. The command does not know what runs: a ser2netweb that runs with that data
folder shows the update as being installed within seconds, notes in it which mappings and
CAN buses run (for the new version's check of itself) and reports how it ended; without one,
the new version's check of itself is that it starts. For the Windows service, run the
service's exe from an elevated prompt with the service's data folder (`--data-dir`); for the
Linux binary of
`ser2netweb-install.sh`, `sudo ser2netweb --update` hands the release to root's updater.

**Updating by hand** (what the banner shows where ser2netweb does not install the release
itself; `ser2netweb --about` names the kind):

| Installation | Update |
|---|---|
| Windows exe, run by hand | download `ser2netweb-windows-x64.exe`, check it against `SHA256SUMS`, replace the exe |
| Windows service | the new exe, from an elevated prompt: `ser2netweb-windows-x64.exe --install-service` (in place, the data stays) |
| Linux binary with `ser2netweb-install.sh` | the new binary, unit, script and `SHA256SUMS` in one folder, then `sudo sh ser2netweb-install.sh` |
| Linux binary by hand | replace the binary, restart |
| `.deb` / `.rpm` from the repository | `sudo apt update && sudo apt install --only-upgrade ser2netweb`, `sudo dnf upgrade ser2netweb`, `sudo zypper update ser2netweb` |
| `.deb` / `.rpm` from its file | `sudo apt install ./ser2netweb_X.Y.Z_amd64.deb`, `sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm` |
| AUR | `yay -Syu ser2netweb-bin`, then `sudo systemctl try-restart ser2netweb` |
| pip / pipx | `pipx upgrade ser2netweb` or `python -m pip install --upgrade ser2netweb`, then a restart |
| Homebrew | `brew upgrade ser2netweb && brew services restart ser2netweb` |
| Snap | updates itself; now: `sudo snap refresh ser2netweb` |
| winget / Scoop / Chocolatey | `winget upgrade haliskilic.ser2netweb`, `scoop update ser2netweb`, `choco upgrade ser2netweb` (a service: `--install-service` again) |
| a distribution's package | the distribution's package manager (its version may come later) |
| Docker | `docker compose pull && docker compose up -d` |
| source checkout | `git pull` (or the new source unpacked over it), then a restart |

**Windows: when the exe installs the update itself.** A service can't replace the exe it
runs, so it starts the downloaded exe as its installer
(`<data>\updates\staged\<version>\ser2netweb-windows-x64.exe --apply-update`), which goes on
when the service stops. That process checks the file against the release's manifest and
`SHA256SUMS` once more, and refuses: a place an account other than SYSTEM and Administrators
can change (the data folder, a folder above it that such an account could rename,
`%ProgramFiles%\ser2netweb`), a version that is not newer than the installed one, a second
update while one runs. Then it stops the service, puts the new exe in place of
`%ProgramFiles%\ser2netweb\ser2netweb.exe` (a named service: `<name>.exe`), starts the
service and waits up to two minutes for the new version to say that it runs as before. When
the new version does not start, reports a problem or says nothing, the exe it replaced is put
back and started again (*rolled back*). Each step is in `<data>\updates\update.log`. After an
update that went well the replaced exe stays as `ser2netweb.exe.previous` until the next
update has succeeded; to go back to it by hand, from an elevated prompt:

```
sc stop ser2netweb
move /y "%ProgramFiles%\ser2netweb\ser2netweb.exe.previous" "%ProgramFiles%\ser2netweb\ser2netweb.exe"
sc start ser2netweb
```

(the `move` once `sc query ser2netweb` says STOPPED; what an older version does with a newer
`config.json`: *Going back to an older version* in
[Configuration & state files](#configuration--state-files)). An exe run by hand replaces its
own file when its folder can be written: the running exe is renamed to
`ser2netweb.exe.previous`, the new one takes its name, and ser2netweb runs on as the old
version until it is restarted; to go back, stop it and give the two files their names back.

**pip / pipx: the way back.** Before pip replaces it, the version that runs is kept as a
wheel in `updates/previous/` in the data folder, made of its own files as pip installed
them (each one checked against the SHA-256 pip noted for it; nothing is downloaded for it).
That folder and what is in it are never used through a link, and only when they are the
account's own and nobody else can write them; `ser2netweb --update` run as root writes them
as the data folder's owner. What pip installs, the release as the copy, is a private copy
of the file, checked against its SHA-256 first.
When the new version, at its start after the update, does not run as the one before did
(its check of itself, step 4 above), it installs that copy again
(`python -m pip install --force-reinstall --no-deps --no-index`), says so (*rolled back*,
`update_failed`) and runs on until it is restarted: the version before runs from the next
restart. Each start of the new version is counted as soon as its configuration is read,
before its mappings and CAN buses start; the third start after two that did not finish that
check (they stopped or crashed within their first 90 seconds) installs the copy again right
there, before anything runs, and goes on as above. A check that went well is never undone
by the count. The dependencies pip changed for the new version stay as they are.
The copy stays until the next update; to go back to it by hand, with ser2netweb stopped:
`python -m pip install --force-reinstall --no-deps <data folder>/updates/previous/ser2netweb-<version>-py3-none-any.whl`.
Where the copy can't be made (a file of the package was changed after pip installed it),
the update goes on without that way back, and the log says so before pip runs. A new
version that fails before its start is counted (while it loads its configuration, or before
that), or hangs, does not go back by itself: use that command.

**A cluster:** the dashboard's cluster panel lists each node's version, its update ring and
what its update check found (nodes before 3.3.0: a dash); each node checks for itself, from
its own sources (another node among them: *From another cluster node* above). An admin can
have a release installed on several nodes from one of them: *Updating the cluster* below;
a few nodes can take each release first, the others installing it by themselves only once
it runs well there: *Update rings* below.

### Updating the cluster

From one node, an admin has a release installed on other nodes of the LAN cluster, one
after another: the dashboard's cluster panel → *Update nodes…* (it is there when a node can
take a release), or `POST /api/v1/updates/rollout`. Each node still decides for itself and
installs only what its own update check offers and verified itself.

- **Which nodes.** A node can be updated from another when it is online and its link to
  this node is signed (not a node running 2.8.0 or older), it runs 3.3.0 or newer with its
  updates not *Off*, its installation installs a release and restarts by itself (the Windows
  service, the Linux binary of `ser2netweb-install.sh`), it runs an older version — and its
  own admin allows it: `"allow_peer_install": true` in its `updates` (Settings → *Updates*
  on that node; off by default). This node takes part without that setting (its admin starts
  the rollout) when its own check offers the release. The form says why each other node
  can't.
- **What a node accepts.** A request signed with the cluster key that names the version, the
  rollout and who asked on which node; nothing else (no source, file, path or hash). A node
  whose check does not offer that version yet checks once. It installs the release only when
  it verified it itself (GitHub's attestations, or a folder's or web server's files compared
  with GitHub's): one only another node vouched for, one that could not be verified and one
  trusted as configured wait for that node's own admin, and a pre-release, the same or an
  older version, or a version whose installation failed there before is never installed. A
  minor or major release is installed — the rollout is the admin's approval — and that
  node's audit log says so (`update_approve`); its `update_install` names who asked
  (`USER@NODE (rollout ID)`).
- **The order.** The node chosen as *First* (else the first one) is updated alone; once it
  runs the new version and its check of itself went well, the others follow in the panel's
  order, *Nodes at a time* (1 to 5) together, this node last. A node where something runs
  that an installation interrupts (a capture, a replay, a lent CAN adapter) is asked again
  every minute for half an hour, then skipped — or updated anyway with *Also when something
  runs*. A node that is offline at its turn, refuses (with its reason) or stays busy is
  *skipped*, which is no failure. A node whose update fails, is rolled back or says nothing
  for 20 minutes stops the rollout: no other node is asked, and the optional notification
  *Update failed* (`update_failed`) names it.
- **Progress.** The panel shows each node's state — waiting, asked, installing, installed,
  failed, rolled back, skipped — and why, while the rollout runs and afterwards. *Stop* asks
  no other node; those asked already finish. `updates/rollout.json` in the data folder keeps
  the rollout: when this node restarts — for its own update, which comes last, or for any
  other reason — it goes on, and the last rollout stays shown until the next one. This
  node's audit log has `update_rollout_start` (the version, the nodes, how many at a time,
  forced or not), `update_rollout_stop` and `update_rollout_end` (how it ended).
- **REST** (an admin token): `GET /api/v1/updates/rollout` (the rollout, or `{"state":
  "none"}`); `POST /api/v1/updates/rollout` with `{"version": "X.Y.Z", "nodes": ["<id>",
  …], "canary": "<id>", "batch": 1, "force": false}` — the nodes' IDs (Settings → *LAN
  cluster* on each; this node's own for itself) —, 202, or 409 `cluster_off`, `busy` (one
  runs), `not_found` (no node's check found that version), `not_eligible` (`nodes`: each
  one's reason); `POST /api/v1/updates/rollout/stop`. The REST API 1.6.0 has the feature
  `update-rollout`.

### Automatic installs

In the mode *Automatic* (Settings → *Updates* → *Mode*; `"mode": "auto"`) ser2netweb
downloads and verifies a new release as *Download* does, and installs it by itself only when
all of this holds:

- it is a **patch release** (3.3.0 → 3.3.1);
- **this node verified it itself**: from GitHub with the attestations of the manifest and of
  this installation's file; from a folder, a web server or another cluster node only when
  this node compared the release with GitHub's itself. A release that rests only on the word
  of the cluster node that relays it (GitHub out of reach here), a folder's release that was
  not compared with GitHub (the comparison unticked) and a *not verified* one are not
  installed by themselves;
- the installation **restarts ser2netweb itself**: the Windows service, the Linux binary of
  `ser2netweb-install.sh` (the latter for a release from a source root's updater trusts:
  GitHub, or what `update-trust.json` lists). pip and a program run by hand download it and
  say *ready to install*: an admin installs it and restarts ser2netweb;
- installing this version never failed here, and the release updates from this version by
  itself (its `min_from`);
- it is **inside the maintenance window**: on the days ticked, from *Starts at* (the
  server's local time) for *Length* minutes; a window that crosses midnight belongs to the
  day it began, and on a day the clock changes it may be an hour shorter or longer. Every
  day for 1440 minutes is any time. Nodes with the same window don't all restart at once:
  each starts up to half the window (at most 30 minutes) into it, always the same for its
  node ID — the time Settings → *Updates* and the banner show is this node's own — and
  nothing starts in the window's last five minutes;
- **nothing runs that it would interrupt** (what *Install* lists: a lent CAN adapter, a
  capture, a replay, a job, a timeline recording, a mapping's timed capture, an import that
  waits; live changes not saved as default don't hold it up: its log line says how many
  the restart drops); else it looks again every five minutes until the window ends, then
  the next window.

It then installs as an admin's *Install* does (the backup, the hand-over, the new version's
check of itself, the rollback), with `auto` as who asked in the audit log (`update_install`).
It tries once per version and window: an installation that could not be handed over (a
staged file that changed after it was verified, say) is tried again in the next window; one
that was rolled back or failed is not tried again by itself (an admin may install it).
Settings → *Updates* and the dashboard's banner say what it waits for and from when.

**Approvals.** A minor or major release, and one that this node did not verify itself, waits
for an admin's approval: the banner and Settings → *Updates* say why (*a minor release*,
*verified only by the cluster node N*, *not verified*, *not compared with GitHub*), with
**Approve for the window** beside *Install* (now). An approved release is installed in the
next window by the rules above (as `auto (approved by <admin>)`; one that is not verified is
downloaded then, and the approval kept in its `staged.json`); **Withdraw the approval** takes
it back. An approval is for one version on this node: it is kept in `update-state.json` and
the audit log (`update_approve`, `update_unapprove`) and dropped when that version is
installed or the check offers another release. The notification *New ser2netweb release*
and the log say "approval needed" for such a release.

**A node that is switched off at night.** *If this node was off during its window*
(`window.missed`): *wait for the next window* (`wait`, the default), or *install soon after
it starts* (`at-start`): a node that did not run during its last window installs ten minutes
after its start, by the same rules, until the next window begins.

**Other nodes.** *Let an admin of another node of the LAN cluster have a release installed
here* (`allow_peer_install`, off by default) is for a rollout from the cluster panel. Such a
request names the version and nothing else; it is taken only when signed with the cluster
key (never from a node of 2.8.0 or before), only for the release this node's own check
offers and verified itself, and only on an installation that restarts by itself; it may be a
minor or major release (the audit log has `update_approve` with who asked) and, when that
admin says so, interrupt what runs here. Off: such a request is refused.

**REST.** `GET /api/v1/updates` has `install.auto` (`null` in another mode): its `state`
(`off`, `nothing`, `manual`, `approval-needed`, `waiting-download`, `waiting-window`,
`waiting-busy`, `install`, `installing`, and since 3.5.0 `waiting-ring`: *Update rings*
below), `why`, the `reasons` of an approval (`minor`, `major`, `relay`, `unverified`,
`unchecked`), `approved` (`by`, `at`), the `window` (`in`,
`next_at` when the next one begins, `ends_at`, `missed`, `catching_up`, and `node_at`: from
when this node installs, its own start in the window it is in or the next one, or when it
catches up), `next_try_at` and `ring` (*Update rings* below).
`POST /api/v1/updates/approve` with `{"version": "X.Y.Z"}` (`"approve": false` withdraws it;
an admin token) answers 200 with the status, or 409: `not_auto` (another mode: install it
with `POST /api/v1/updates/install`), `not_found`, `not_needed` (a patch release this node
verified itself), `updates_off`. In `config.json`:

```json
"updates": {"mode": "auto", "allow_peer_install": false,
            "window": {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "02:00",
                       "length_min": 60, "missed": "at-start"}}
```

### Update rings

In a LAN cluster, a few nodes can take a release first and the others wait until it runs
well there. The releases and where they come from stay the same (GitHub, a folder, a web
server, another node); only *when* the mode *Automatic* installs one differs. Settings →
*Updates* → *Update ring* (`updates.ring`, `updates.ring_wait_days`):

- **Early** (`"ring": "early"`): this node takes a release as before — by the rules of
  *Automatic installs* above, or as its admin installs it. Mark a few nodes of the cluster
  early: a test bench, a line that can stop, one of each kind of installation.
- **Main** (`"ring": "main"`, the default): the mode *Automatic* installs a release here by
  itself only when, beside every rule above, its **ring gate** is open:
  - every early-ring node this node heard from in the last 24 hours runs that release (or a
    newer one) well: its check of itself after the update passed (a node updated another
    way — its package manager, Docker, by hand — has no such check), and it has been up for
    half an hour since it last started, so a node that keeps restarting never counts. A
    newer release counts only when that node's installation of this one did not fail;
  - no early-ring node failed to install it or was rolled back from it. Each node tells
    the cluster the releases whose installation failed there (not why), so this is seen
    also when it has gone on to a newer release since, or this node was away meanwhile.
    Such a release is **held**: it is not installed here by itself, and that is remembered
    for that release, also when that node goes silent or leaves the early ring; only a
    later installation of the same release on that node that holds, in whatever ring it is
    then, takes it back. The next release is judged afresh;
  - an early-ring node was seen running it well at all: an early ring this node only hears
    nothing from opens nothing (whoever can block the LAN could open the gate otherwise);
  - no early-ring node it hears from uses a node ID that another node uses too (copies of
    one installation, which the cluster panel points out): their answers can't be told
    apart, so the gate waits and names the ID until each copy has an identity of its own;
  - and *Main ring waits at least* (`ring_wait_days`, 0–60 days, default 0) have passed
    since an early-ring node was first seen running it well — counted by this node, from
    when it first saw that; with no early-ring node to go by, from when this node's check
    found the release.
- An early-ring node not heard from for more than 24 hours is not waited for (it is listed
  as *not heard from*), unless the last time it was heard from it was installing that
  release, or running it with its check of itself still under way: that holds it. One not
  heard from for a week is forgotten (what it failed stays remembered, and so does a release
  it went silent installing: that release stays held until that node's own later
  installation of it holds); once every early-ring node is forgotten, the cluster counts as
  having no early ring.
- With no early-ring node and no wait (the default, and every node upgraded from an older
  version) the gate is always open, as before: nothing is held up until an admin marks
  nodes early or sets a wait. A main-ring node in the mode *Automatic* with the LAN cluster
  on does read the other nodes' answers while a release is offered: once an hour (*How the
  nodes know* below).

The gate does not hold up an admin: **Install** installs the release at once, and a rollout
from the cluster panel (*Updating the cluster* above) is not asked either. An **approval**
of a minor or major release (*Approvals* above) does not open it: an approved release
waits for the gate as well, then for the window. In the modes *Notify* and *Download*
nothing is installed by itself; the gate is shown for information.

**What it shows.** The dashboard's banner and Settings → *Updates* say what the main ring
waits for: *This node (main ring) installs ser2netweb X by itself on <date>* (the end of the
wait, or this node's time in the window after it; *once approved, on <date>* for a release
that waits for an admin's approval too), *… once the early ring runs it: A: yes, B: not yet
(runs 3.4.0)*, or *Held: the early-ring node A was rolled back from ser2netweb X* — with
**Install** beside it. The cluster panel's node table has a *Ring* column (early,
main, — for a node before 3.5.0, which has no ring) and lists the early ring's nodes first.
The log says when a release waits for the ring and when its gate opens or holds it; the
audit log has `update_ring_open` and `update_ring_hold` (the mode *Automatic*).

**How the nodes know.** Each node tells the cluster its ring in the answer the cluster panel
already reads (`/api/cluster/local`: the cap `update-rings`, `updates.ring` — also while its
updates are *Off* — and `updates.failed`, the releases whose installation failed there). A
main-ring node reads those answers only while a release is offered, and only from nodes
whose link is signed with the cluster key; nothing else is asked and nothing leaves the
LAN. In the mode *Automatic* it asks at most every 15 minutes — once an hour while the ring
changes nothing (no wait, no early-ring node known, no failure noted) — and once more just
before it installs a release by itself. In the modes *Notify* and *Download* it asks only
when its dashboard, Settings → *Updates* or the REST API shows the ring, at most every 15
minutes; an early-ring node never asks. It keeps each early-ring node's last answer (its
name, version, install state, last installation, the releases that failed there and when
it was heard from) and, per release, when it found it, when an early-ring node first ran it
well and which ones failed it, in `update-state.json`, so a restart forgets nothing (a time
there later than the clock, after the clock ran ahead, counts as now). A node before 3.5.0 has no ring and does not wait; it ignores the
two settings (its log notes them as unknown) and leaves them out when it saves
`config.json`, which writes them only when they are not the default.

**REST.** `GET /api/v1/updates` has `install.auto.ring` (the mode *Automatic*): `ring`,
`wait_days`, `gate` (`open`, `waiting`, `held`), the release it is about (`version`), `why`,
`ready_at` (when the wait ends or ended), `waiting_for` (the early-ring nodes that don't run
it well yet), `early` (each early-ring node not forgotten: `id`, `node`, `version`, `state` —
`healthy`, `checking`, `installing`, `behind`, `failed`, `rolled-back`, `shared` (its node
ID is used by another node too), `silent` — and `heard_at`),
`held_by` and `hold` (`failed`, `rolled-back`, `silent`); `install.auto.state` is
`waiting-ring` while the gate is not open. The REST API 1.8.0 has the feature
`update-rings`. In `config.json`:

```json
"updates": {"mode": "auto", "ring": "main", "ring_wait_days": 3}
```

### Fleet updates

![Fleet updates](screenshots/07-fleet.png)

The **Fleet updates** page (the top bar's *Fleet updates*, admins only; `/fleet`) shows, in one
table, this node, the nodes of the LAN cluster (while the cluster is on) and **remote nodes**
added there by their address and a REST API token: what each runs, how it is installed and
whether it updates itself, what its update check found (the release, patch / minor / major,
an approval it waits for, the mode *Automatic*'s state and the ring gate), its update ring,
when it last answered and its state — *reachable*, *unreachable*, *token refused*,
*certificate changed* (or *not confirmed*). Every ser2netweb has the page; there is no
separate program.

**Actions.** Tick nodes, then:

- **Refresh** asks them again;
- **Check now** has each one check for a release (as its own *Check now*: at most once a
  minute);
- **Approve** approves the release each one offers (or the one chosen under *Release*) for
  its maintenance window (the mode *Automatic*: *Approvals* above);
- **Install** installs it on each one now — the release each node offers, or the one chosen
  under *Release* on the nodes that offer it — this node last (it restarts);
- **Roll out** is the cluster panel's rollout (*Updating the cluster* above) over the nodes
  ticked, remote nodes too: one node first, then *nodes at a time*, stopping at the first
  failure; *Also when something runs on a node…* as there.

Each node's result (done, skipped and why, failed and why) stays shown under *Last action*
until the next one, and the audit log has `fleet_check`, `fleet_approve`, `fleet_install`
(who, the release, each node's result), the rollout its `update_rollout_*` records; each
node's own audit log names who asked. *What each node does not take, and why* lists the
rest.

**What each kind of installation can do.** The Windows service and the Linux binary of
`ser2netweb-install.sh` install a release and restart by themselves: *Install* and *Roll out*.
pip / pipx and an exe or binary run by hand install it, then need a restart by hand
(*Install*; a rollout leaves them out). The `.deb` / `.rpm` / AUR packages, Docker,
winget, Scoop, Chocolatey, Homebrew, the snap, a distribution's package and a source checkout
don't install anything themselves: the table shows the **command** to run on that node
(*Installation* → *Command*), and *Install* skips them with it.

**Cluster nodes** are asked with the signed cluster calls, as the cluster panel asks them:
*Install* and *Roll out* only where that node's admin allowed it (*Let an admin of another
node … have a release installed here*, `allow_peer_install`), and *Check now* and *Approve*
on nodes of 3.5.0 or later with the same setting on (an older node: Install and Roll out
only, under the same rule).

**Remote nodes** — a node of another network, or one that is not in this node's cluster —
are asked through their REST API with the token this node keeps for them.

- **Add a node…:** its address (`https://host:port`, the address of its web UI; a path
  when it is behind a reverse proxy), an optional name (else its own), and **May install
  updates** (ticked by default; unticked: *monitor only* — the page shows it and refreshes
  it, nothing else). *Connect* asks it `GET /api/v1/health` (no token) and shows the
  **SHA-256 fingerprint of its certificate**: compare it with Settings → *Admin TLS* on that
  node, which shows it, and tick that it is the node's. Then its token:
  - **paste a token made on that node:** Settings → *REST API token* → *More tokens* there,
    role **Fleet: monitor and update** (or **Fleet: monitor** for a node added monitor
    only);
  - or **create it on the node** (3.5.0 or later; `https://` only — over plain HTTP the
    password would cross the network in clear, so paste a token there): the user name,
    password and two-factor code of a **local admin account** of that node. They go to that
    node once, over the connection its confirmed certificate protects, and are kept nowhere;
    that node makes a
    token with the scopes the boxes ask for (*Fleet: monitor and update* with *May install
    updates*, else *Fleet: monitor*, and **History: read** when ticked — this node then
    shows that node's [traffic history](#other-nodes-and-all-history) too; one
    token, several scopes; named `fleet-<this node's name>-<6 hex digits>`; a node before
    3.6.0 makes the fleet scope alone, and the page says history needs 3.6 there), applies
    its sign-in limits and records it in its audit log (`api_token_enroll`). A directory
    (LDAP) or SSO account can't make one (a token must not outlive what the directory says
    of the account): paste a token instead. Should the node then not be added (its token
    refused, a certificate changed meanwhile), the page names the token it made, to revoke
    there, and the audit log has `fleet_node_add_failed`.

  The node is added when it answers `GET /api/v1/info` with that token; the audit log has
  `fleet_node_add`. **Remove** forgets the node and its token here (revoke the token on that
  node too).
- **Tokens with a scope** (on the remote node, Settings → *REST API token* → *More tokens*,
  as a role): **Fleet: monitor** reaches `GET /api/v1/info`, `/status`, `/health` and
  `/updates`, nothing else; **Fleet: monitor and update** also `POST /api/v1/updates` (check
  now), `/updates/install` and `/updates/approve`. Every other route of the REST API, the CAN
  stream and the web UI refuse them (403). They install and approve only a release that
  node **verified itself** (from GitHub with the attestations, or a folder's or web server's
  release compared with GitHub's): `approve_unverified` is refused (403), and a release that
  rests on a cluster node's vouch, was not verified or not compared with GitHub is refused
  (409 `not_verified`) — that node's own admin installs or approves it. The same holds for
  *Approve* from another node of the cluster. A full admin token works too, but the page warns
  that it grants far more than it needs; a viewer or operator token is monitor only. A node
  before 3.5.0 has no scopes: give it a viewer token (monitor only) or an admin token
  (monitor and update). **History: read** (3.6.0) adds the traffic history's reading calls;
  a token may have several scopes (the role *Scopes (tick them below)*), and its scopes are
  changed on that node in place by its admin (*Scopes…* on its row; no API token may):
  no new token, nothing to re-add here. The table's *token:* line names them.
- **Certificates.** From the first contact on, this node talks to the remote node only while
  it presents the certificate confirmed then (its fingerprint is kept as `tls_sha256`) — a
  self-signed certificate is fine — or one a CA this system trusts issued for the address's
  host name. Another certificate (a new self-signed one after *Generate*, or a man in the
  middle) is refused before anything is sent, the token included: the table says
  *certificate changed*, shows the new fingerprint and offers **Confirm this certificate**
  (compare it with that node's Settings → *Admin TLS* first; audited as
  `fleet_node_certificate`).
- **Plain HTTP** (`http://`) is used only for a node added with **I trust this network**
  (`plain_http_trusted`): its token then crosses the network in clear, readable by anyone on
  the way, and the table marks it *HTTP*. Without the tick nothing is sent to it. Turn on
  *Admin TLS* on that node instead where you can.
- **What is sent.** Only to the addresses added (and, for a scan, to the range scanned); a
  direct connection (no proxy of the environment); no redirect is followed (enter the
  address it leads to); every answer is read up to a limit, with short timeouts. The token
  goes only to its own node, as `Authorization: Bearer`.
- **The tokens are kept in `config.json`** (`fleet.nodes[].token`), in plain text: this node
  has to send them. They are never shown again, never in an answer of the REST API, and
  kept by a backup restore unless its accounts and credentials are restored too (as the
  cluster key).

**Scan the network…** looks for nodes on this site's own network: a range of at most 256
addresses (a `/24`, or a `/120` of IPv6) of a private, link-local or loopback network
(10.x, 172.16–31.x, 192.168.x, fd00::/8, …; a public range is refused: add such a node by its
address), on up to four ports (default 8080, 8443, 443). Each address is asked
`GET /api/v1/health` — no token, no password — over HTTPS, then HTTP, with short timeouts and
at most 32 connections at a time; what answers as ser2netweb is listed with its protocol and
certificate, each with **Add**. It runs only when an admin starts it, never by itself, and
is in the log and the audit log (`fleet_scan`: who, the range, the ports). A node does not
tell its name or version before a token is given: the table shows them once it is added.

**REST** (an admin token; no scope reaches these):

- `GET /api/v1/fleet/nodes` (`?fresh=1`: ask every node now) — each node: `key` (what the
  actions name it by: a node ID, `fleet:<id>` for a remote node), `kind` (`self`, `peer`,
  `remote`), `name`, `addr`, `url`, `version`, `status`, `updates`, `ring`, `can` (each
  action: `""` or why not), for a remote node its `token` (`role`, `scope`, `scopes`,
  `history`: it may read the traffic history there, `full`: what it may do there — never the
  token), `tls`, `fingerprint`, `pinned`, `plain_http`;
- `POST /api/v1/fleet/nodes` `{"url", "token", "name", "may_install", "plain_http_trusted",
  "tls_sha256"}` → 201; 409 `tls_unconfirmed` / `tls_mismatch` (with `tls_sha256`, the
  certificate it presents: confirm it and send it again; not needed for one a trusted CA
  issued for the name), `token_refused`, `not_ser2netweb`, `plain_http`, `exists`; 502
  `unreachable`;
- `DELETE /api/v1/fleet/nodes/{id}`; `POST /api/v1/fleet/nodes/{id}/certificate`
  `{"tls_sha256"}` confirms the certificate it presents now;
- `POST /api/v1/fleet/actions` `{"action": "refresh" | "check" | "approve" | "install" |
  "rollout", "nodes": [keys], "version", "force", "batch", "canary"}` → 202, then
  `GET /api/v1/fleet/actions` (each node's result; the rollout's as
  `GET /api/v1/updates/rollout`);
- on the node a page adds: `POST /api/v1/fleet/enroll` `{"user", "password", "totp",
  "scope", "label"}` (`application/json`; no token) → 201 `{"token", …}`; 401, 403 (not an
  admin), 409 (the name is taken), 429 (the sign-in's limits); 3.6.0 also takes `"scopes"`
  (a list, instead of `"scope"`) and answers `scopes`;
- `GET /api/v1/updates` has `ring` and `ring_wait_days` at the top in every mode, and
  `GET /api/v1/info` this node's `name`, `id` and the calling token's `caller` (`role`,
  `scope`; 3.6.0: `scopes`). The REST API 1.9.0 has the feature `fleet`; 1.10.0
  `history-fleet` (several scopes, `GET /api/v1/scoped-tokens`, the other nodes'
  history).

In `config.json` (written only when there are remote nodes; the tokens with a scope in
`scoped_api_tokens`, written only when there are some):

```json
"fleet": {"nodes": [{"id": "3f1c2a9d8e7b6a50", "name": "line-7",
                     "url": "https://192.168.10.7:8080", "token": "s2n_…",
                     "tls_sha256": "<64 hex digits>", "plain_http_trusted": false,
                     "may_install": true}]}
```

A release before 3.5.0 notes `fleet` and `scoped_api_tokens` as unknown keys at its start
(the Settings page lists them), does not use them and leaves them out when it saves
`config.json`: its page has no remote nodes, and the tokens with a scope stop working there
(they never act with more than their scope); `backups/` keeps the 3.5 file, to restore after
upgrading again.

### Linux binary: the updater

Where `ser2netweb-install.sh` installed the binary, ser2netweb runs unprivileged and its
program, `/usr/local/bin/ser2netweb`, is root's: a root service of its own puts a new release
in place. The script installs two units for it. `ser2netweb-update.path` sees ser2netweb's
request (`updates/request.json` in the data folder) and starts `ser2netweb-update.service`,
which runs the installed binary once, as root, in a sandbox. It believes nothing in the data
folder, which is the service account's: it asks GitHub itself for the release's manifest,
checksums and attestations (of the manifest and of the binary, both required), installs only
a release newer than the one installed, checks the SHA-256 of the staged file while it copies
it, restarts `ser2netweb` (and `ser2netweb-helper` when it runs), and waits two minutes for
the new version's report; without it the binary before is put back and started again.
`journalctl -u ser2netweb-update` tells each step.

- **What it accepts:** GitHub, and what root's `/etc/ser2netweb/update-trust.json` lists
  (owned by root, writable by nobody else; missing: GitHub only).
  `sudo sh ser2netweb-install.sh --update-source /mnt/updates/ser2netweb` (a folder or an
  `https://` address; more than once) writes it:
  ```json
  {"format": 1, "require_github_match": true,
   "sources": [{"kind": "github"}, {"kind": "folder", "path": "/mnt/updates/ser2netweb"}]}
  ```
  A folder or web server is compared with GitHub's release of that version. On a network
  without internet access set `"require_github_match": false`: the folder is then all there
  is to trust, so it must be root's (not the account ser2netweb's, not writable by
  everyone), and a web server `https://`.
- **The binary before** stays as `/usr/local/bin/ser2netweb.previous` until the next update
  that holds. Back by hand: `sudo install -m 0755 /usr/local/bin/ser2netweb.previous
  /usr/local/bin/ser2netweb && sudo systemctl restart ser2netweb` (with the helper:
  `sudo systemctl try-restart ser2netweb-helper`).
- **Stopped halfway:** from the moment it replaces the binary until the update has ended,
  the updater keeps a note of root's next to it (`/usr/local/bin/.ser2netweb.update`). When
  it is killed or the machine goes down in between, `ser2netweb-update.path` starts it again
  for that note, at once or at the next boot, and that run finishes the update before
  anything else: by the new version's report (it restarts ser2netweb and asks for its check
  of itself again where that report is not there), it keeps the new binary or puts the one
  before back; a binary not replaced yet stays as it was. Should the new binary not run here
  at all, the unit has the binary before (`ser2netweb.previous`) finish it, which puts
  itself back and does nothing else (a request waits for the installed binary; nor while
  another update holds the updater's lock). The units of `ser2netweb-install.sh` 3.4.0 or later do that (run the script
  of the release once more for them); with older ones the updater finishes it at the next
  update. Another update
  asked for since means the new binary was never checked: it is kept only when the new
  version itself asked for that update (it ran), else the one before is put back and
  ser2netweb restarted, and that update follows. `ser2netweb-install.sh` waits for an update
  at work (it takes the updater's lock, `/usr/local/bin/.ser2netweb.lock`) and drops such a
  note: the binary it installs takes that update's place.
- **A proxy:** `sudo systemctl edit ser2netweb-update`, then `[Service]` and
  `Environment=HTTPS_PROXY=http://proxy.example:3128`.
- **Off:** `sudo systemctl disable --now ser2netweb-update.path` (on again: `enable --now`),
  or the script's `--no-self-update`. Updates then go through the script, as before.

---

## Configuration & state files

All state lives in the **data dir** (default `data/`; `--data-dir`, or with `--config` the
config file's folder). The data directory is locked to owner-only (POSIX `0700`; Windows
`icacls` owner/SYSTEM/Administrators), so the files inside aren't readable by other users,
and on Linux/macOS the files the server creates are owner-only too. That applies to a folder
ser2netweb made or one holding only its own files (the ones below): a folder with other files
in it (`--config /etc/ser2netweb.json`, a home directory) keeps its permissions, only the
config file (and `backups/`, `logs/`, `traces/`) is made private, and the start-up log warns
when other accounts can use the folder — give ser2netweb a folder of its own:
- `config.json` — admin IP, password hashes, all mappings (atomic write), and the secrets
  ser2netweb has to use itself, in plain text (see *Secrets* below).
- `backups/` — the `config.json` every change writes, and the one it replaces when that
  isn't kept yet (newest 50, and besides them up to 10 an admin keeps under [Change
  history](#change-history)): the newest backup is always the current `config.json`.
  Starting or stopping a mapping adds no backup but updates the newest one, so it doesn't
  push out the backups of real changes. A new backup's name sorts first also after the
  clock went back (it takes the newest backup's time with the next number; the list then
  also shows when it was really saved). The
  list shows which release wrote each one. Download or restore one under Settings →
  *Configuration backups*. A restore first shows what changes
  for sign-in and access, then brings back the mappings and settings; the user accounts
  and passwords, the REST API tokens (the accounts' own too, and whether they are switched
  on) and the cluster key stay as they are unless you tick the box to restore them too
  (that also signs everyone else out). *Only its mappings*
  (and its CAN buses, and its mappings' bootloaders without their secret fields) goes
  through the import preview. A restore is applied like a reload of
  `config.json` (see below): mappings it leaves as they are keep running with their clients, its admin
  TLS is used at once (files that can't be loaded refuse the restore), its admin UI address
  at the next start. A restore can be undone too; a downloaded backup leaves out the
  session key. The list names each backup's accounts and marks the kept ones; an admin can
  delete one backup or all of them there (not a kept one: *Stop keeping* it in the change
  history first; *Delete all backups* leaves the kept ones). Deleting a user leaves the account (with its password
  hash) in the backups made before — a restore with accounts would bring it back — so
  *Remove it from the backups* takes an account that no longer exists out of every backup
  that has it (the rest of each backup stays as it was). All of it is audited. The
  backups are the versions of the [change history](#change-history), which compares them and
  restores one mapping or CAN bus from one (operators too, without the secrets); a reload of
  `config.json` keeps the file it applied there as well. `backups/authors.json` notes who
  wrote each backup (the account, how, from where, when), for the change history; an entry
  goes with its backup (deleted, or pruned by *Retention*), *Remove it from the backups*
  takes an account's entries out too, and a release before 3.6.0 leaves the file as it is
  ([personal data](PRIVACY.md)). `backups/kept.json` names the versions kept for good (the
  note, who kept them, when); a release before 3.9.0 leaves it as it is.
- `all.log` — global activity (size-rotated): also every REST API request but the
  successful polls of `/status`, `/health`, `/ports`, `/metrics` and `/openapi.json`, with the
  token's name, and the warnings and errors of the web server and other libraries (an
  address the admin UI can't use, a request it can't parse, the traceback of a request that
  failed; each message at most once a minute). On Windows, when another program holds it
  open and it can't be rotated, it is written on and rotated later, its older files kept.
  The Windows service also writes `service.log` (what Python itself reports, e.g. a crash;
  the previous start's kept as `service.log.1`) and, when it stops on an error, an entry in
  the Application event log; `audit.log` — sign-ins and failed ones, config changes, console / hex view
  opens, consoles that wrote to a device, trace downloads, mapping and audit exports and
  refused REST API tokens: who/from where/what (rotated). Searchable under Settings → *Audit
  log* (letter case and accents ignored, as on the dashboard), CSV export (UTF-8, commas, for
  scripts) and *CSV for Excel* (UTF-16 with tabs: opens in Excel by double-click with Turkish
  letters and columns intact, whatever the regional settings). Every `all.log` line is also
  written to stdout,
  which systemd's journal or Docker's container log keep under their own retention;
  `SER2NETWEB_LOG_STDOUT=off` keeps the lines in `all.log` only. `all.log` has a line with the
  client's IP address for every web UI page and change: Settings → *Audit log* → *Web UI
  requests in all.log* can log only changes and refused requests, or none (sign-ins and
  the audit records are logged either way).
- **Retention.** By default the logs keep their size limits however old the records are
  (all.log 10 MB × 6 files, audit.log 5 MB × 2, the newest 50 backups; a mapping log 15
  days). Logs hold IP addresses, user names and raw serial data, so a period can be set
  under Settings → *Retention* (admins): then all.log and audit.log begin a new file once
  their first record is a fifth of that many days old and delete a file once its first
  record is older — nothing older is kept, and at least four fifths of the period stay as
  far as the sizes allow (audit.log then keeps up to 6 files) — the mapping logs keep at
  most that many of their 15 days, and configuration backups named for an older time go,
  never the newest 5 nor the versions kept under [Change history](#change-history). Checked at once when the period is saved (the mapping logs at the next
  hourly check) and then every hour; a clock set ahead while ser2netweb
  runs deletes nothing early (ages count from the clock at start-up plus the time it has
  run). Restoring a backup from before 2.9 resets the period to 0 (off). The copy of every
  log line on the standard output is kept by whatever collects it: Docker caps it with the
  `logging:` options of `docker-compose.yml` (or the `local` driver), systemd's journal with
  `MaxRetentionSec=` / `SystemMaxUse=` in `/etc/systemd/journald.conf`.
- `logs/<id>.log` — per-mapping log, its History panel's **Log** tab (hourly maintenance:
  lines older than 15 days are dropped, but never the last 1000 the Log tab shows, so a
  clock that jumps ahead or a
  corrected date doesn't empty it; with a shorter period set under Settings → *Retention*,
  nothing older than that stays, however few lines are left; a log over 100 MB is cut to
  90 MB).
- `traces/<id>-<name>` — a mapping's traffic trace. Traces are kept **only here** and
  rotate at their size limit (default 10 MB × 3 old files). Full paths from v2.7 configs
  are reduced to the file name, which is logged at start-up. A trace that can't be written
  (folder removed, disk full, no file handle left) pauses instead of stopping: the
  dashboard row and the Trace files tab say why, ser2netweb tries again every few seconds (making
  the folder again) and the trace then notes how many bytes are missing. A trace also
  pauses before the disk fills up: while the data folder's disk has less than 256 MB free
  (5% of a larger disk, at most 1 GB), checked at each new file and every 8 MB written; it
  goes on by itself once there is 10% more. Rotated files past a lowered *Rotated trace
  files kept* are deleted when the trace starts. Traces hold the raw traffic in both
  directions, personal data and passwords typed to a device included:
  delete them in History → Trace files once they are no longer needed (the file being written
  begins again with the next traffic), or have them deleted after a number of days without
  writes under Settings → *Retention* (off by default; checked every hour; the same panel
  shows the disk's free space and when traces are paused, `/metrics` has
  `ser2net_data_free_bytes`, and the *data disk almost full* notification can say so; a file a mapping
  keeps writing into begins anew once it holds traffic from that many days ago, so it goes
  too, that many days after its last write). Deleting a
  mapping deletes its traces; those of mappings a replace import or a restore removed stay until
  the next start (an undone restore finds them), which deletes them and logs how many.
- `can/<bus id>/`, `logs/can/<bus id>.log`, `traces/can/` — a CAN bus's own files, its log
  (trimmed like a mapping's; the bus page's **Log** tab shows its last 1000 lines) and its
  traces. They exist only once a CAN bus is set up; those
  of a bus that is gone are deleted at the next start, which logs it.
- `tls/` — certificate/key if self-signed is generated, and the TLS files uploaded in the
  browser (`uploaded-<hash>-cert.pem`, `-key.pem`, `-ca.pem`, set as the relative paths
  `tls/uploaded-…`). A relative TLS path (admin UI, a
  mapping or its MQTT connection: certificate, key, CA files; not the LDAP CA file) is a file
  in the data directory, e.g. `tls/cert.pem`,
  so it keeps working when the data directory moves. An absolute path that is no longer
  there after a move or a restore on another machine (native to Docker `/data`, another
  `--data-dir`, a backup from another host) and pointed into a `tls` folder is taken from
  this data directory's `tls/` (logged at start-up, and config.json is saved with the new
  path); backups and imports from before the move are handled the same way.
- `setup-code.txt` — the one-time code for first-run setup through a host name; it exists
  only until the first admin account does.
- `cert-notices.json` — which *TLS certificate about to expire* notifications were sent
  (per certificate file: its end date and the threshold), so a restart does not send them
  again. Deleted, they are sent once more.
- `update-state.json` — the update check's: when the next check is due, what the last one
  found, GitHub's ETag with the release's manifest and `SHA256SUMS`, the versions a *New
  ser2netweb release* notification went out for, the version that ran last, the versions
  whose installation failed, how the last installation ended, for the mode *Automatic*
  an admin's approval, the window its loop last ran in and its last attempt, and for the
  update rings the early-ring nodes' last answers and, per release, when it was found, first
  run well by an early-ring node and which ones failed it (*Update rings*). Written only
  while updates are on, or after an update from the command line (see *Updates*). Deleted,
  the next check comes 15 to 45 minutes after the next start.
- `history/` — the traffic history of every mapping and CAN bus (3.6.0,
  [Traffic history](#traffic-history)): a folder per line (`m-<mapping id>`, `c-<bus id>`) with
  its segments (`00000001.s2h`, ...) and `manifest.json`, kept up to the line's size; a gone
  line's until an admin deletes it; `notice.json` once an admin has read the dashboard's
  notice; `anchors.log`, each line's chain head every hour (a hash chain of its own, see
  *Hash chain*); `archive.json`, what each archive destination has of each line (its watermark,
  [Archive destinations](#archive-destinations)), `archive-missed.json`, the records each
  destination missed (counted once), and `.archive-tmp/` while a file is made for one. Private to ser2netweb's account, as the rest of the data folder.
- `updates/` — a release that is installed by ser2netweb itself: `staged/<version>/` holds
  this installation's file of the release with its `update-manifest.json`, `SHA256SUMS`
  and `staged.json` (what was verified, and who approved a release that could not be); while
  an installation is under way also the small files its processes hand to each other
  (`request.json`, `pending.json`, `result.json`, `outcome.json`), and `update.lock`, which
  keeps two updates apart. One staged release is kept; it and the hand-over files go once
  the update has ended. Deleted while no update runs, a release is downloaded again when it
  is installed.
- `jobs/` — the console's finished jobs (commands, sequences, file transfers): per job its
  status and result (`<ended>-<id>.json`) and its transcript (`<ended>-<id>.transcript.gz`),
  the last 500 jobs or 200 MB, the oldest deleted first; `running-<id>.json` while a job
  runs (a leftover one is listed as *interrupted* at the next start). Deleted by hand, the
  jobs are gone from the list.
- `transfers/` — a file uploaded for an XMODEM / YMODEM transfer from the console, until it
  has been sent (deleted then, and at every start).
- `bootenv/<mapping id>/` — the [Bootloader environment](#bootloader-environment)'s
  snapshots of a mapping's board (the last 100 per mapping; 3.6.0).
- `config.json`'s `console_library` (3.6.0) holds the console's saved commands and
  sequences: `shared`, `mappings` (by mapping id) and `users` (by account), each a list of
  items as the REST API shows them ([Console commands and sequences](#console-commands-and-sequences)).
- `sparkplug-bdseq.json` — the `bdSeq` of each Sparkplug B edge node's (group/node) last
  session; after a restart the numbering goes on from there. Deleted, the next start begins
  at 0.
- `hang.log` (and `hang.log.1`) — every thread's stack when the event loop watchdog ended
  ser2netweb (see Run as a service); `service.log` (and `.1`) — the Windows service's own
  log (above, with `all.log`).
- `ser2net.lock` — held while ser2netweb runs, so a second ser2netweb can't use the same data
  directory; `admin-requests/` — where `--set-password`, `--sign-out-all` and `--reload` hand
  their request to the running ser2netweb (see below).

**Secrets:** `config.json` holds, in plain text, the LDAP bind password, the OIDC client
secret, the SMTP password, the webhook URL (which often carries a token), each mapping's
MQTT broker password and MQTT client key password, the TLS key passwords (a mapping's and
the admin UI's), the cluster
key (enough to read and change the mappings of every node) and the session key `secret_key`
(with the accounts in the same file, enough to make a valid sign-in), and the two-factor
sign-in key of each account that uses it, and the REST API tokens of the remote nodes of
*Fleet updates* (`fleet.nodes[].token`: this node sends them). Local passwords are kept as
scrypt hashes and this node's own REST API tokens only as hashes. `backups/` holds earlier copies
of the same file (a downloaded backup leaves out the session key), and the mappings export
holds the MQTT passwords and the MQTT and TLS key passwords. On this machine only the account ser2netweb runs as can
read them; treat every copy — a copied data folder or Docker
volume, a disk or VM image, a downloaded backup, an export — like a password vault.
[SECURITY.md](../SECURITY.md) (*Stored secrets*) lists what to change after such a copy leaked.

**Personal data:** account names (an LDAP or SSO name is often an e-mail address), IP
addresses, sign-ins and failed sign-ins are recorded in `config.json`, `backups/`,
`all.log*` (and its stdout copy in the journal or Docker's log), `audit.log*` and `logs/`.
Notifications, LDAP, SSO, MQTT and the cluster send data off the host only when you set them
up, and there is no telemetry. **[docs/PRIVACY.md](PRIVACY.md)** lists what is kept
where and for how long, who can see it, the settings that keep less, and how to answer an
access request or erase one person or the whole installation.

**Times** in `all.log`, stdout, `logs/<id>.log` and `audit.log` (also its viewer and CSV
export) are the server's local time with its offset from UTC: `2026-11-06 12:00:00+03:00`,
so the hour repeated when daylight saving time ends stays apart and a container's UTC lines
can't pass for local time. Lines written before 2.9 have no offset; the first 19 characters
are the same, so old and new lines in one file read alike (in older versions too). Lines in
trace files keep `YYYY-MM-DD HH:MM:SS` in the server's local time (the panels name its
zone), backups are named in UTC, and the live hex view shows the server's times in the
browser's time zone and says which. A log shipper that matches the old format with a regular expression needs
the optional offset (`[+-]HH:MM`) after the seconds. In Docker the zone is UTC unless `TZ`
is set ([`docs/DOCKER.md`](DOCKER.md)).

Mapping ids (the `<id>` above, also used by the REST API) are 1–64 letters, digits or `_`,
and not a Windows device name (`con`, `nul`, `com1`, `lpt1` …); new mappings get 12 hex
digits. An id in any other form (hand-edited or imported) is
replaced when the config is loaded or the file is imported; the start-up log or the import
preview says so.

**Changing `config.json` while ser2netweb runs:** ser2netweb reads it at start-up and then works
from its copy in memory. After an edit by hand or by a tool (Ansible, a copied file), have it
read the file again — no restart: `systemctl reload ser2netweb` (an instance:
`systemctl reload ser2netweb@<name>`; all three units have `ExecReload`) or `kill -HUP <pid>`
(SIGHUP, Linux/macOS; `docker kill -s HUP ser2netweb`), `ser2netweb --reload` with the same
`--data-dir` (`/var/lib/ser2netweb` for the binary's unit, `/var/lib/ser2netweb/<name>` for an
instance; any platform, also for the Windows service and in a container) or Settings →
*Configuration backups* → *Reload config.json*. The file is checked as an edit is: when it
can't be read or doesn't validate (a value of the wrong type in a changed mapping, two
mappings on one port, no user accounts, a TLS pair that doesn't load, MQTT TLS files that
can't be used, an MQTT client ID, command topic or Sparkplug B node another enabled mapping
uses on the same broker) nothing changes and `all.log` says why. Other values are read as
at start-up: text in a number's place is converted, an unusable value takes its default,
with a load note in `all.log` (see REST API: *A value may be sent as text*). Otherwise it is applied part by part: a mapping whose settings didn't
change keeps running with its clients (one that should run but doesn't is started), a
changed one restarts, a removed one stops, a new one starts; the cluster restarts only when
its settings changed. The admin UI's certificate files and those of unchanged TLS mappings
are read again for new connections (a renewed certificate: e.g. certbot's
`--deploy-hook "systemctl reload ser2netweb"`). The admin UI's address takes effect only at the
next start (the log, the reply and Settings say so), as do `--data-dir` / `--config` and the
environment variables. In a terminal, SIGHUP from the terminal closing still ends ser2netweb
(cleanly). The log line and the audit record (`config_reload`) say what changed; the file
applied is kept in `backups/`, a version of the [change history](#change-history). An edit that
isn't reloaded is noticed within seconds (a WARNING in `all.log`, a banner in Settings). A
change saved meanwhile — in the UI, a start or stop, an LDAP/OIDC sign-in — is not refused,
but it writes the configuration in use: the edited file is kept in `backups/` first, and
`all.log`, the audit log (`config_outside_edit_replaced`) and Settings name that backup, with a
link to restore it. So reload before saving anything else.

**Starting over:** stop ser2netweb, then delete the data directory (or everything in it; keep
`tls/` to reuse a generated certificate). Deleting only `config.json` resets the accounts,
settings and mappings, but `audit.log` (and its rotated copies), the rotated `all.log.1`–`.5` and
`backups/` stay (the logs and traces of mappings that no longer exist are deleted at the
next start), and whoever completes
the first-run setup next sees that audit log — the earlier users' names, addresses and
failed sign-ins — and those backups, with the earlier accounts and secrets, in Settings.
Don't do it while ser2netweb runs: its next save writes the configuration it has in memory,
accounts included, back to `config.json`. Copies outside the data directory stay too: the
journal (`journalctl -u ser2netweb`), Docker's container log (`docker compose down -v` removes
it with the `/data` volume, see [docs/DOCKER.md](DOCKER.md)) and messages
notifications have sent. To get back in after a lost password, use `--set-password`
instead (see Security): it keeps everything else. `admin-requests/` only holds a
command-line request until the running instance takes it.

**Going back to an older version:** stop the service and copy the data folder first. A
release drops the settings it doesn't know at its first save — 2.7.x at once in Docker (with
`SER2NETWEB_BIND_IP` it saves at every start) — and 2.7.x keeps no backups; it also refuses
Modbus coil / discrete-input points (fn 1/2), so a config with them doesn't start there.
Since 2.9.0 the newest backup is always the current `config.json`, so the newer file is still
in `backups/` after an older release replaced it: after upgrading again, restore it under
Settings → *Configuration backups*. A `config.json` written by a newer release (its
`written_by`), or with settings this release doesn't know, is reported at start-up and on
that page. From 3.5 to 3.4 or older: the update ring's settings (`updates.ring`,
`ring_wait_days`), the remote nodes of *Fleet updates* (`fleet`) and the tokens with a
scope (`scoped_api_tokens`) are reported as unknown and left out at the first save, so
those tokens stop working there. From 3.6 to 3.5 or older: the console's saved commands and
sequences (`console_library`) are reported as unknown and left out at the first save (the
backup keeps them). From 3.8 to 3.7: the mappings' bootloader settings (`bootenv.boards`)
are left out at the first save, and 3.7 runs from the profiles' own as before — what was
changed in 3.8 is not there (*Upgrading to 3.8.0* in [Bootloader
environment](#bootloader-environment)). From 3.9 to 3.8 or older: the marks of the versions
kept under Change history (`backups/kept.json`) are ignored, so the older release prunes a
kept version like any other (beyond the newest 50, by *Retention*) and *Delete all backups*
deletes it; copy the ones you need out of `backups/` first. The file stays as it is: back
on 3.9 the marks of the versions still there apply again. With this release's systemd units, a release before 2.9.0 ends on
`systemctl reload` (it took SIGHUP as stop) and systemd leaves it stopped: put the older
release's unit back, and remove the `notify.conf` drop-in, which such a release never
answers.

**Copying an installation** (a disk or VM image, a copied data folder or Docker volume):
`config.json` holds the node's identity — its cluster id (`instance_id`) and the key that
signs sign-ins (`secret_key`). Copies would hide each other in the cluster, and a sign-in to
one would be valid on the other. Delete both entries from `config.json` before taking the
image (new ones are made at the next start). Copies that already run are reported in the log,
the fleet view and Settings → LAN cluster; there, *Give this node a new identity* gives one of
them a new id and session key (everyone signed in to it is signed out).

**Session lifetime:** Settings → *Web UI access* → *Session lifetime* (default 8 hours).
When a session ends, the dashboard says so instead of going on showing old states (it
doesn't reload, so an open form keeps its changes; with unsaved changes the link signs in
in a new tab), and signing in again leads back to the page you were on. What an action did,
or why it failed (with the server's reason), appears at the bottom of the window; a panel
whose refreshes fail is marked *not up to date*. The mapping form asks before unsaved
changes are thrown away. In the console, **Shift+Tab** moves the keyboard focus out (Tab
goes to the device).
**Import:** shows a preview first; choose *merge* (update mappings with the same name, add
the new ones) or *Replace*. Settings an export of an older version doesn't have (2.7's
Modbus points have no `writable`, no trace rotation, no Sparkplug B, ...) are named in the
preview; a merge keeps their current values, *Replace* gives them the defaults. The
one-step import of 2.7 scripts (a POST without `step=preview`) still replaces all mappings
from a JSON file; a classic ser2net file is taken only through the preview.
**Export** writes the mappings as a UTF-8 JSON file (non-ASCII names and topics as they are,
like `config.json`); the import reads it (and the escaped files of older versions).
**Bootloaders travel with their mappings** (3.9.0): the export also holds each exported
mapping's bootloader settings (mapping → **Edit** → **Bootloader**) and default environment,
and the profiles those name, under a `bootenv` key shaped as `config.json`'s (`boards`,
`mappings`, `profiles`; a profile with only what an apply writes — its variables,
parameters, write method, RAM address, protected and volatile variables, saveenv, the
reboot check). It never holds the bootloader's secret fields — the autoboot stop string, the
Linux login password, the reset webhooks' URLs and header line: a board's `credentials` say
`********` for one that was set, nothing more. A node without any bootloader exports what
3.8 did. An admin's import — of such an export, of a `config.json`, or a backup's *Only its
mappings* — brings them by the id the import gives each mapping (a merge by name keeps the
existing id). A file that **speaks about bootloaders** — an export with a `bootenv` part, a
`config.json` or backup written by 3.8.0 or later — is taken as it is: each of its mappings
gets the board and default environment the file has for it, and *none* where it has none,
as *Restore as it was* in the [change history](#change-history) does. A file that **says
nothing about them** — an export of an older release, or of mappings without a bootloader
— leaves each mapping's own; a `config.json` written before 3.8.0 brings the boards the
upgrade to 3.8.0 makes of it (for a mapping it makes none for, the mapping's own stays). A
backup of this node written before 3.8.0 (*Only its mappings*, and a whole restore) is read
as the change history reads it: the boards its upgrade made then, by that upgrade's own
save — not by what the data folder holds now — and *none* for the others; when that save
can't be read now, the restore is refused (try again). The preview's rows say which
applies. **Secret fields never come from a file:** a mapping
updated in place keeps its own, a new one has none — the preview names those to fill in,
and a webhook reset without its URLs becomes *none*, as a Copy's does. A part of the file
that can't be used here (a board with a field of another version, a default environment
that doesn't fit the profile it then names — a value that is no parameter of it, the other
bootloader type of the board the mapping ends up with — or whose profile is in neither) is
left out with why, and that part of the mapping stays as it is; the rest comes. A profile
the file brings is added when no profile has its name and an imported default environment
names it (up to the 200 profiles that can be kept); one of that name stays as it is, also
when its content differs (the row says so), and the default environments name it. They
are saved at once, in the import's own save (they are no live settings); an operator's
import leaves them as they are, and its preview says so. The preview shows each mapping's
bootloader after the import (its type and default environment's profile) and, for one it
updates, what changes — a mapping that is the same but for its bootloader counts as
updated; a board regular expression this version refuses makes the preview (and a REST dry
run) say the import can't be applied. Releases before 3.9.0 import such a file as well:
they ignore its `bootenv` key and take its mappings and CAN buses as before.

---

## Testing

Unified test runner — the portable suite (no hardware, no socat) runs on every OS:
```bash
python3 tests/run_all.py            # portable suite (Windows + Linux)
python3 tests/run_all.py --socat    # + socat-based data-path tests (Linux)
python3 tests/run_all.py -v         # also show the output of passing tests
python3 tests/run_all.py -j 4       # 4 files at a time (-j auto: one per CPU); the files that
                                    # need the machine to themselves run alone at the end
```
The socat tests use virtual serial ports (Linux); no hardware needed, and single files run
directly (`python3 tests/web/test_rest_api.py`). The browser layout test, the half-open TCP test,
the standalone-executable test, what CI runs and the development setup:
[CONTRIBUTING.md](../CONTRIBUTING.md).

---

## License

ser2netweb is **dual-licensed**:

- **Open source — [GNU AGPL-3.0](../LICENSE):** free to use, study, modify and share. If you distribute it, or run a modified version as a network service, you must make your complete source code available under the AGPL-3.0.
- **Commercial license:** for closed-source products, devices or SaaS without the AGPL-3.0 obligations — see [COMMERCIAL_LICENSE.md](../COMMERCIAL_LICENSE.md) or email **mail@haliskilic.com.tr**.

Bundled third-party components keep their own licenses — see [`THIRD-PARTY-NOTICES.md`](../THIRD-PARTY-NOTICES.md);
the full texts inside an executable: `ser2netweb --licenses`. The LGPL-licensed ldap3 stays
in the executable as plain source files; `SER2NETWEB_LIB_OVERRIDE=<dir>` loads another
version of it. Reporting a vulnerability: [SECURITY.md](../SECURITY.md).

Every page of the web UI ends with the licence and a **Source code** link (signed in: also
the version and **Licences**, a page with the licence texts this copy carries — LICENSE,
NOTICE, the commercial licence and the third-party notices, or in an executable its
`THIRD-PARTY-LICENSES.txt`). A modified version that others use over a network has to offer
them its source (AGPL-3.0 section 13): point the link at it with `SER2NETWEB_SOURCE_URL`
(`https://git.example.com/our-ser2netweb`; a value that is not an http(s) address is not used,
with a start-up warning).

Contributions are welcome! On your first pull request you'll be asked to sign a one-time [Contributor License Agreement](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823); you keep the copyright to your work.

Copyright © 2026 Halis KILIÇ.
