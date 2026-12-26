---
title: "Features: serial, network, web UI, security"
description: "What ser2netweb does: TCP, UDP and serial↔serial bridges, raw, telnet, RFC 2217 and TLS, the web UI, notifications, accounts, REST API, AI assistants, CAN."
---

**🌐 [Türkçe](../tr/kilavuz/features.md) · [English](features.md)**

# Features

What ser2netweb does, area by area: the bridges and their protocols, the web UI, monitoring, notifications, accounts, the REST API, AI assistants and the LAN cluster, CAN and the platforms. The Modbus gateway and MQTT have [a page of their own](modbus-mqtt.md).

## Serial and network

- **Transports:** TCP **server** (listen), TCP **client** (connect-out), **UDP**, and
  **serial↔serial** bridging; optional per-mapping **TLS** for TCP bridges (client
  certificates, server checks by CA file or fingerprint: see [Security](security.md)). UDP sends the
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
  [`docs/VIRTUAL-COM.md`](../VIRTUAL-COM.md)). A telnet or RFC 2217 subnegotiation longer
  than 1 KiB (real ones are a few bytes) ends that client's session, and the log says why.
  **Serial BREAK:** a telnet client's BREAK (IAC BRK: PuTTY's *Special Command → Break*,
  `send brk` in telnet) and an RFC 2217 client's (SET-CONTROL BREAK on/off, or IAC BRK)
  reach the serial line after the data sent before them (a telnet BREAK lasts 0.25 s unless the mapping
  sets another length); a
  read-only mapping sends none, and a BREAK an RFC 2217 client leaves on is turned off when
  it disconnects. BREAKs sent in one go with no data between them are one, and at most a few
  are carried out from one go. Raw TCP has no in-band BREAK. Commands keep their order with
  the data: what a client sends before an RFC 2217 setting change goes out at the old
  setting. An RFC 2217 client is also answered on SIGNATURE (`ser2net`, or the mapping's
  **RFC 2217 signature**), on the BREAK / DTR / RTS and inbound flow control queries and on
  the line/modem state masks; flow control is one mode at a time. An unsupported telnet
  option is refused each time it is asked for.
- **Client-side virtual COM:** recipes to surface a remote port as a local `COMx`/`tty`
  (pySerial `rfc2217://`; Linux ttynvt for an rfc2217 mapping, `socat` for a raw one;
  Windows com0com + hub4com's `com2tcp-rfc2217.bat`, HW VSP3) — see
  [`docs/VIRTUAL-COM.md`](../VIRTUAL-COM.md).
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
- **Find a device by its USB identity:** tick the box in the mapping form (**Serial line**) and the adapter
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
  (a priority client evicts the oldest when the port is full), max connections (1 by default),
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
    (`port_linger_s`, 2 by default) after the last one left, and once the device has taken
    what that one sent, so another program can use the device in between. The open string
    then goes out at each of those opens, and RTS / DTR are set each time. The web console
    counts as a client; the hex view, MQTT and the poll string do not open the port.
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

## Web UI

- **Dozens of mappings:** add/edit/delete/start/stop from one screen, with live status.
  A summary above the list (3.10.0) counts the mappings running, stopped and with a
  problem, those with an alert (a no-data alarm, Modbus units not answering, no MQTT
  connection, safe values written) and the connected clients: a click on a count shows
  only those mappings, a second click all of them; with CAN buses, their count (running /
  all, and their alerts raised) leads to the CAN page. Search, state filter (*Running*,
  *Stopped*, *Problems*, *With clients*, *With alerts*), sorting and start/stop/restart of
  the selected mappings (*Select all shown*; a bulk action acts on the ticked rows the
  filter shows and asks first). A serial port or an address longer than its column is cut
  at its start, so that the end that tells them apart stays (`…-if00-port0`), and shows in
  full when pointed at. The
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
  live change ([Change history](change-history.md)).
- **Turkish / English UI:** pick **TR / EN** in the top bar (remembered per browser);
  otherwise the browser's language or the admin's default (Settings → Web UI access), which
  notifications use as well. Logs, the audit log and the REST API stay English.

## Monitoring and traces

- **Prometheus, Grafana & centralized Syslog (RFC 5424):** ready-to-import Grafana dashboard
  (`packaging/monitoring/grafana-dashboard.json`), Prometheus alert rules & scrape config,
  and built-in RFC 5424 Syslog forwarding (UDP / TCP / TLS 1.2+) for audit records, alerts,
  and service logs under **Settings → Syslog (RFC 5424)** — see
  [Monitoring & Syslog](../MONITORING.md).
- **Observability:** per-mapping traffic trace (hex/timestamp, rotated files, downloadable
  from the UI), Prometheus `/metrics`, an audit log page, live log viewer, an in-browser
  **serial console** (xterm.js over WebSocket — watch traffic or type to the device; it opens with
  the device's [last output](console.md#earlier-output)) and a
  timestamped **live hex view** of both directions. The dashboard's **In / Out** counters
  (also `bytes_in` / `bytes_out` in `/api/v1/status`, `ser2net_mapping_bytes_in_total` /
  `ser2net_mapping_bytes_out_total` in `/metrics`) are the bytes read from and written to
  the serial device, counted once however many clients share it (serial↔serial: A → B /
  B → A). Data from the network that could not be written to the device (its port was not
  open or closed before the device took it, the client's session ended first, or a UDP
  datagram found the queue full) is counted as dropped (`bytes_dropped`,
  `ser2net_mapping_bytes_dropped_total`), flagged on the dashboard and logged.
- **Traffic history** (3.6.0): every mapping and CAN bus keeps who connected, when and from
  where, what went to the device and came back, and what happened on the line, in a
  circular store of a size per line with a hash chain; a History tab with filters, follow
  mode and Modbus decoding, downloads as text, CSV, JSON Lines, pcapng, CAN log formats or
  a raw archive ([Traffic history](traffic-history.md)); [marks](traffic-history.md#marks)
  (3.13.0) that name a moment, and downloads between two of them; the history sent to a folder, SFTP,
  FTPS, SMB, WebDAV or S3-compatible storage file after file, and encrypted configuration
  backups ([Archive destinations](archives.md)).
- **Console commands and sequences** (3.6.0): saved commands (shared, per mapping, per
  account), step-by-step sequences with waits, checks, pacing, an echo check and
  parameters, run on the server on one mapping or many at once with their own values (a
  table or CSV), alone on the port while they run, with transcripts; XMODEM / YMODEM file
  sending; all of it in the REST API too ([more](console.md)).
- **One REST call for a question and its answer** (3.13.0): bytes to the device and exactly what it
  answered, ended by a delimiter, a length, a pattern or a pause ([REST API](rest-api.md)).
- **BREAK length, repeat and SysRq** (3.13.0): a BREAK of a chosen length, one every second while
  a device starts, and Linux SysRq keys, from the console and over REST
  ([more](console.md#break-and-sysrq)).
- **DTR and RTS by hand** (3.13.0): switched from the console, over REST and in sequences, with
  named patterns per mapping such as a board's reset
  ([more](console.md#dtr-rts-and-reset-patterns)).

## Notifications

- **Notifications:** a webhook (JSON, Slack, Microsoft Teams, Discord, Telegram) and/or
  e-mail (SMTP). On by default: a device is lost or comes back, a mapping fails to start, a
  connect-out mapping loses or regains its remote server, a **board may be powered off** (a
  reset's power-on request failed: [Bootloader environment](bootloader.md)). Ticked in Settings
  when wanted:
  clients come and go, a sign-in fails, the data disk is almost full (below the free space
  at which traces pause; all.log warns in any case), **no data from a device** (a mapping's *No-data alarm*, in its
  form's *Alarms*: the port is open but the device has sent nothing for that many seconds, or, for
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
  the **system clock stepped** while ser2netweb runs (see [*Time synchronisation*](service.md#time-synchronisation)),
  **safe values written** (a gateway wrote points to their `safe_value`: the broker or the
  Sparkplug primary host was away for their `safe_after_s`), a **new ser2netweb release**
  (once per release), **ser2netweb updated** (the first start of a newer version), an
  **update failed** (see [*Updates*](updates.md)), **traffic content matched** (a mapping's content
  rules: a text, regular expression or hex bytes in what the device sends or is sent, with
  a short excerpt), a **content rule switched off** (its regular expression took too
  long; see [Content alerts](content-alerts.md)), a **CAN bus alert** raised or over
  ([CAN buses](can.md)), a line's **traffic history** not recording, with a gap or with a
  broken chain ([Traffic history](traffic-history.md)), and an **archive destination** failing
  or behind ([Archive destinations](archives.md)).
  Settings → *Notifications* lists the events in eight areas — *Serial lines*, *Network and
  clients*, *LAN cluster*, *Updates*, *Traffic history and archive*, *CAN buses*,
  *Bootloader and power* and *System* — each with an **All** box that ticks or clears its
  events; under an event a short line explains it, and says what personal data it sends
  where it sends any.
  Repeats are suppressed (a device or a remote server lost again, or back again, within the
  repeat interval is sent when the interval ends, if it is still so), at most 20 messages go out
  a minute, 15 of them for clients and failed sign-ins (all.log names what was left out), and a
  test message can be sent. The webhook and the e-mail are sent at the same time: one that
  doesn't answer doesn't hold up the other. The same events are logged in all.log whether or not they are
  sent.
  With a public URL (Settings → Reverse proxy) each message ends with it, and the JSON
  format has a `url` field. The client events send the client's IP address, a failed
  sign-in the account name (or `(unknown user)`) and the IP address; *Leave out personal
  data* sends addresses only as their network (`10.0.5.x`, IPv6 /48), no account names and no
  traffic excerpts,
  and e-mail can go to each recipient separately. Messages are in the default language set
  under *Web UI access* (English while that is the browser's language). SMTP user names and passwords and webhook URLs may contain Turkish
  (any non-ASCII) letters: the credentials are sent UTF-8 encoded (SMTP AUTH PLAIN / LOGIN /
  CRAM-MD5), the URL IDNA- and percent-encoded. A user name and password in the webhook URL
  (`https://user:password@host/path`) are sent as HTTP Basic authentication.
  **Microsoft 365** (`smtp.office365.com`, `smtp-mail.outlook.com`): Microsoft turns the sign-in
  with a user name and password (SMTP AUTH with
  Basic authentication) off by default for existing organizations, step by step from the end of
  January 2027. Settings → *Notifications* and the start-up log say so when such a server is
  set. Since 3.13.0 e-mail can go through Microsoft 365 **without a password**, with an app
  registration ([Alert mail through Microsoft 365](alert-mail.md)). Otherwise an admin of the
  organization can
  [exempt up to 50 mailboxes](https://techcommunity.microsoft.com/blog/exchange/reminder-smtp-auth-basic-authentication-will-be-disabled-by-default-soon/4583078)
  until 31 March 2027, or you send through a mail relay of your own or another mail server,
  or use a webhook (Teams, for example).

## Security and accounts

- **Security:** password (set on first access, scrypt), optional two-factor sign-in
  (TOTP codes from an authenticator app) per local account, CSRF, signed-cookie sessions,
  login rate-limiting, strict security headers; sessions end at logout, on a password
  change, per user or for everyone (Settings), and a lost password is reset with
  `ser2netweb --set-password` (see [Security](security.md)).
  For trusted networks the login requirement can be switched off under **Settings → Web
  UI access** (visitors then use the UI with a chosen role; see [Security](security.md)).
- **Multi-user / RBAC:** `admin` / `operator` / `viewer` roles — viewer is read-only and
  watches what the devices send; operator manages mappings and also sees what is sent to
  the devices (hex view, trace files: where a password typed at a device prompt ends up);
  admin does everything plus user management. Existing single-password setups migrate
  automatically to one `admin` user.
- **LDAP / Active Directory auth (optional):** users authenticate by binding to the
  directory; LDAP group membership maps to a role. Works alongside local accounts;
  needs `ldap3`. LDAPS / StartTLS check the server's certificate (the system's CAs or
  your own CA file). Setup for Active Directory and OpenLDAP: [`docs/SSO.md`](../SSO.md).
- **OIDC single sign-on (optional):** authorization-code flow with PKCE, with Keycloak /
  Entra ID / Google / Okta; the id_token is validated (signature/iss/aud/exp/nonce) and a
  claim maps to a role; allowed domains and required claims (3.13.0) limit who may sign in. Needs
  `authlib`. Keycloak, Entra ID and Google settings, and what
  to look for in `all.log`: [`docs/SSO.md`](../SSO.md).

## REST API and LAN cluster

- **REST API:** a JSON API (`/api/v1`) for automation — mapping CRUD, start/stop/restart,
  status and ports; **bearer-token** auth (with a role — `viewer` is read-only); OpenAPI
  3.0 (`/api/v1/openapi.json`). The token is generated in Settings. A change is live until it
  is saved as default (`/live-changes`, `.../save-default`, `.../revert`).
- **AI assistants (MCP):** an assistant that speaks the Model Context Protocol lists the lines,
  reads what the devices sent and searches the traffic history at `/mcp`, with a REST API token;
  off by default ([more](ai-assistants.md)). With an **assistant token** (3.14.0) it also works on
  the lines chosen for it: sends commands, resets a board, runs saved sequences, sends CAN frames.
  Each right is off, on or asks a person first; whoever types in the console takes the line over,
  and one click pauses all assistants ([in a lab](ai-lab.md)).
- **LAN cluster (fleet management):** nodes on the same network **auto-discover** each
  other (signed UDP broadcast — no mDNS) and one node shows **every node's mappings in a
  single table** (the dashboard's **LAN cluster** panel: it folds away, each browser
  remembers whether it is folded, and a folded panel is not refreshed), each row tagged
  with its host (name + IP) and each node's **health**
  (uptime · version · running/total). Operators can **remotely start/stop/restart and edit**
  a peer's mappings from that view (3.11.0: as on the dashboard, **Start** or **Stop** and
  **History** on the row, the rest in its **More** menu). For routed/L3 networks broadcast can't reach, add
  **manual peers** (host:port). Trust = the **same shared key** on every node (any
  characters, Turkish letters too; it is Unicode-normalised (NFKC) before use, so the same
  key typed or pasted elsewhere matches); off by default, enable under Settings → LAN cluster.
  Requests between nodes are **signed** with the key instead of carrying it (only nodes
  running 2.8.0 or older still get the key itself; see [LAN cluster](cluster.md)). Peers are
  always contacted directly, never through an HTTP proxy (`HTTP(S)_PROXY` / `ALL_PROXY`
  apply to webhooks and SSO only). A peer's live changes (3.4.0 and later) show as badges
  and greyed rows of what it deleted live, with **Save as default** and **Back to default**.

## CAN

- **CAN buses:** USB-CAN adapters (SocketCAN on Linux, Kvaser CANlib on Windows) shared over
  the network: a live trace, the identifiers, sending under a transmit policy and locks, a
  diagnosis, bit timing, driver tests, DBC signals, a rest-bus simulation, alerts, MQTT,
  recordings (captures on triggers, a flight recorder, a continuous trace), replay of log
  files and a serial + CAN timeline; the
  `ser2netweb-can` client (MIT) with a python-can interface and vcan / Kvaser bridges;
  socketcand, SLCAN, cannelloni and pcapng services; lending the adapter over USB/IP. See
  [*CAN buses*](can.md) and [`docs/CAN.md`](../CAN.md).

## Packaging and platforms

- **Deployment:** official **Docker** image + `docker-compose`; **systemd** unit;
  Linux+Windows × Python 3.10–3.15 **CI** (GitHub Actions).
- **Fully offline:** the required dependencies are bundled as wheels, so no internet is
  needed (the optional ones: see [*Offline install*](install.md#offline-install-no-internet-machine); the standalone binary has them all).

---

**Next:** [Modbus and MQTT](modbus-mqtt.md) · **Related:** [Install & run](install.md) · [Usage](usage.md) · [Use case: share a USB serial device](../use-cases/share-serial-port.md)
