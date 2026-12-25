---
title: "Usage: add, start and edit mappings"
description: "Using the ser2netweb web UI: add a mapping, start, stop, copy and edit it, the console, the History panel, Settings, /metrics and shared serial ports."
---

**🌐 [Türkçe](../tr/kilavuz/usage.md) · [English](usage.md)**

# Usage

Working with the web UI: adding a mapping, starting, stopping, copying and editing it, the row's buttons, the console, the History panel, Settings and /metrics.

- **Add mapping:** the form starts with the essentials — name, type (Serial↔Network /
  Serial↔Serial), **Enabled**, the serial port and its parameters, and the network side:
  mode (server/client/udp), protocol, bind/remote IP:port. Everything else is in folded
  sections — **Serial line**, **Clients and access** (the access rules), **Connecting
  out**, **UDP**, **TLS**, **Connections**, **Data handling**, **Alarms**, **Trace and
  console**, **MQTT publishing**, **Modbus register polling → MQTT** and, for admins,
  **Bootloader** — each with a line saying what is in it and a badge such as *2 changed*:
  how many of its settings differ from a new mapping's. A section that doesn't apply (UDP
  for a TCP server, Modbus polling for a raw mapping) is not shown, and a field the browser
  finds invalid opens its section. On a screen 1100 px or wider an index beside the form
  leads to each section, with the same counts; from 721 px on, the buttons (**Create
  mapping** / **Apply**, the one that also saves as default, **Cancel**) stay at the
  bottom of the window.
- **Start/Stop/Restart/Copy/Delete:** per row (Start or Stop on the row, the others in its
  **More** menu). Stop and Restart ask first while clients
  are connected (they are disconnected; a stopped mapping stays stopped); Delete removes
  the mapping's log and trace files too, once the delete is saved as default (every change
  of a mapping is live until then: [Live and default settings](live-settings.md)).
  **Copy** makes a disabled copy named
  `<name> (copy)` (`(copy 2)`, …) on the next free port (for its transport and address,
  not one of ser2netweb's own; searched downwards past 65535), with no MQTT client ID, the
  base topic `<topic>-copy` (`-copy-2`, …) and a Sparkplug B edge node ID made from its
  new name, so it can run next to the original once its serial port is changed.
  A save, Start or Restart whose mapping doesn't start says why in one notice (with what
  to do when another program listens on its port, and, while a listener is retried, that
  it starts as soon as it can listen there).
- **Edit** (the row's **More** menu): an edit form opened before the mapping changed
  (another user or tab, a start or stop, the REST API) is not saved: it comes back with
  your values and a note, and saving it again replaces the changes. A form whose mapping
  was deleted meanwhile comes back as a new mapping. **Apply** changes the mapping live;
  **Apply and save as default** also makes it the default the next start runs; when the
  mapping has a live change, the form shows its differences from the default and **Back to
  default**.
- **The row's buttons** (3.10.0): **Console** and **History** for every role; for
  operators and admins also **Start** or **Stop**, and **More**, a menu with **Restart**,
  **Bootloader** (a mapping with a bootloader), **Edit**, **Copy**, **Save as default** and
  **Back to default** (a mapping with a live change) and, apart, **Delete**. From the
  keyboard, Enter, Space or ↓ opens the menu, ↑ ↓ Home End move in it and Escape closes it.
  Up to 3.9 the menu's items were buttons of the row. The mapping's log and its trace
  files are tabs of **History** (they were the row's **Log** and **Trace** buttons before
  3.8.0, and **Console** was **Monitor**). A mapping with a bootloader also shows operators
  and admins its type and its status under its name: see
  [Bootloader environment](bootloader.md).
- **Console:** live serial terminal in the browser (xterm.js); operators type to the
  device on network mappings that aren't read-only (a Modbus gateway's console only
  watches its bus, and opens in the hex view); their console's **Send BREAK** puts the
  serial line in the break condition for 0.25 s, as a telnet client's BREAK does (audited
  as `mapping_break`; other lengths, repeating and Linux SysRq: [BREAK and
  SysRq](console.md#break-and-sysrq)). It opens with the device's last output (3.13.0; 16 KB unless the mapping
  says otherwise): see [Earlier output](console.md#earlier-output). An operator's text view is a terminal: when the device's output holds a
  terminal query (`ESC [ c`), it answers the device by itself, as full-screen programs expect;
  to only watch a device with a binary protocol, use the hex view, which sends nothing by
  itself. The hex view shows both directions; viewers
  see only what the device sends. When the mapping stops or restarts, the console says so
  and connects again by itself; a browser that doesn't keep up is told how many bytes it
  missed. For a device that sends Turkish (or other) letters in a single-byte code page,
  set the mapping's *Console text encoding* (UTF-8 by default; ISO-8859-9, Windows-1254,
  CP857, ISO-8859-1, Windows-1252, CP437): the console shows its text with it and sends
  what is typed with it, and the hex view's text column too. The bridge passes the bytes
  unchanged either way. Next to an operator's console, the **Commands** panel keeps saved
  commands and sequences, runs them on the server (on several mappings at once too) and
  sends files with XMODEM / YMODEM: see
  [Console commands and sequences](console.md).
- **History:** a panel with three tabs. **Traffic history**: the mapping's sessions and
  events, recorded as they happen ([The History tab](traffic-history.md#the-history-tab)). **Log**: the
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
- **Settings** (an index of the sections your role sees stands beside them on a wide screen
  and marks the one you are reading; in a narrower window it is folded under *On this page*
  at the top): change password, **two-factor sign-in**, **web UI access** (login required /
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
  `/api/v1/metrics`, see [REST API](rest-api.md)): per mapping whether it is enabled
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
  (`ser2net_modbus_unit_poll_errors_total`), and with a pause for units that don't answer
  whether each is paused (`ser2net_modbus_unit_held_off`) and the requests answered meanwhile
  (`ser2net_modbus_unit_held_requests_total`), and the reads answered from memory
  (`ser2net_modbus_from_memory_total`); for every running Modbus gateway the requests per unit
  and result, response times and the line's use
  ([Statistics per unit](../MODBUS-MQTT.md#statistics-per-unit)); for a mapping that publishes to MQTT whether
  it is connected to its broker (`ser2net_mqtt_connected`) and the messages it could not
  hand to it (`ser2net_mqtt_messages_dropped_total`); also `ser2net_up`, the steps of the system clock seen since the start
  (`ser2net_clock_steps_total`), the number of
  mappings (`ser2net_mappings_total`), whether a mapping is past its no-data alarm
  (`ser2net_mapping_no_data`) and the event loop's late heartbeats
  (`ser2net_event_loop_stalls_total`, its lag `ser2net_event_loop_lag_seconds`). Every
  series has its `# HELP` and `# TYPE` line. Without a session a scraper gets `401` (a browser is sent to
  the sign-in page), and successful scrapes are not written to `all.log`.

## Serial ports shared with other programs (Linux)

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
  missing (see [Requirements](install.md#requirements)); **busy:** the mapping of this ser2netweb that has the port open,
  or the kind of lock another program holds.

More — a table from what the dashboard shows to the cause, groups, udev rules, stable
device names, finding who holds a port, brltty and the Raspberry Pi UARTs (the Pi 3/4 mini
UART has no parity: Modbus RTU 8E1 needs the PL011) — in
[`docs/LINUX-SERIAL.md`](../LINUX-SERIAL.md).

---

**Next:** [Live and default settings](live-settings.md) · **Related:** [Console commands and sequences](console.md) · [Security](security.md) · [Serial ports on Linux](../LINUX-SERIAL.md) · [Use case: share a USB serial device](../use-cases/share-serial-port.md)
