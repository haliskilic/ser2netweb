**🌐 [Türkçe](tr/CAN.md) · [English](CAN.md)**

# CAN buses in depth

The full guide to CAN buses; the user guide's [CAN buses: overview](user-guide/can.md) is the
short tour.

A **CAN bus** in ser2netweb is a USB-CAN adapter (a Kvaser Leaf v3, any SocketCAN adapter, or
an adapter python-can knows) plugged into the computer that runs ser2netweb, opened by
ser2netweb and shared over the network: a page in the web UI with a live trace, the
identifiers, sending and the bus settings; a REST API and a live stream for scripts; the
developer-PC client `ser2netweb-can` (a python-can interface, a local `vcan` or Kvaser
virtual channel bridge, Wireshark); standard network protocols (socketcand, SLCAN,
cannelloni, pcapng) for existing tools; or, one PC at a time, the adapter itself over USB/IP.

CAN buses are a separate kind of object, next to the serial mappings: their own list
(`can_buses` in `config.json`), their own pages (**CAN** in the top bar) and their own API
(`/api/v1/can`). Everything is off until an admin sets it up: no bus exists by default, a
bus's network services are off until switched on, and sending is off until switched on.

![A CAN bus's page: the header and the live trace](screenshots/can-02-trace.png)

- [What a bus does](#what-a-bus-does)
- [Requirements](#requirements)
- [Setting up a bus](#setting-up-a-bus)
- [The bit rate on Linux](#the-bit-rate-on-linux)
- [The pages](#the-pages)
- [From developer PCs: shared and exclusive mode](#from-developer-pcs-shared-and-exclusive-mode)
- [Access tokens](#access-tokens)
- [Client recipes](#client-recipes)
- [Network services](#network-services)
- [Lending the adapter over USB/IP](#lending-the-adapter-over-usbip)
- [Diagnosis, bit timing and driver tests](#diagnosis-bit-timing-and-driver-tests)
- [Signals, rest-bus simulation, alerts, MQTT](#signals-rest-bus-simulation-alerts-mqtt)
- [Recording](#recording)
- [Traffic history](#traffic-history)
- [REST API, stream protocol, metrics](#rest-api-stream-protocol-metrics)
- [Troubleshooting](#troubleshooting)
- [The Kvaser Leaf v3 in practice](#the-kvaser-leaf-v3-in-practice)
- [What has not been checked on hardware yet](#what-has-not-been-checked-on-hardware-yet)

## What a bus does

ser2netweb opens the adapter once and hands its frames to everybody who watches: the
pages, stream clients, the services. Each frame gets one sequence number per bus and its
time stamps when it comes in (`ts`: the kernel's or CANlib's receive time, nanoseconds since
the epoch; `hw`: the adapter's own clock when it gives one); both stay with the frame in
the trace, the stream, the downloads and the pcapng output. Classic CAN and CAN FD, 11-bit
and 29-bit identifiers, remote requests, error frames, the error state and counters, the
bus load and the frames per second are shown live.

Frames sent through ser2netweb go through one transmit queue per client and a small window
of frames inside the adapter (4 by default), picked lowest identifier first as the bus's
arbitration would: a client whose frame nobody acknowledges can't fill the adapter for
everybody else. On an adapter that confirms each frame it sends (SocketCAN, a Kvaser
through CANlib, python-can's virtual bus, the simulated bus), a client that sends alone (no
other client has frames waiting, no periodic frame runs on the bus) gets a burst instead once
the bus has acknowledged its first frames: up to 8 ms of bus time inside the adapter (at
most 32 frames, `tx.burst_ms`), so a bulk send keeps the bus busy rather than waiting for
each echo. Another client's frame then waits behind at most that much traffic already in
the adapter (lower identifiers still go first); a periodic frame started meanwhile may have
its first beat up to one burst late, its timing after that is unchanged; and the window is
back at the next frame when another client or a periodic frame wants to send, a frame is not
acknowledged (an error frame) or the path is stuck. A client here is one stream connection,
one service or one REST call: each `POST …/send` is a sender of its own, so a REST client
that keeps two sends waiting at once gets no burst (send the next once the previous is done,
or one larger send with a larger `tx.session_queue`). When the bus stops acknowledging, up to
one burst stays in the adapter and goes out once a node acknowledges again, past its maximum
age; **Flush** drops it. The other python-can interfaces don't confirm what they send: they
keep the window alone, as before.
A frame that is not on the bus within its maximum age (2 s by default) is
given up (`expired`), and a transmit path that has not confirmed a frame for 300 ms is shown
as **stuck** to everybody, with the frame. When received frames were lost meanwhile (see
[Frames lost](#frames-lost)), the confirmation may have been one of them: that frame then ends
as `failed` (`lost`) and the next one goes. Every place that can drop frames counts them and
says so (the header's **Lost**, `lost` events, the pcapng drop counts): loss is never silent.

The hub reopens a missing adapter by itself (it looks every 2 seconds): a USB adapter that
was unplugged and plugged in again comes back with the bus's settings. An interface that
opens but is down is looked at every 2 seconds too, and the log says so once. Frames the
adapter does not take while it is away (an interface taken down by hand) wait in their
queues, up to their maximum age, and go once it takes them again.

## Requirements

### Linux (SocketCAN)

- **A SocketCAN adapter**: `ip -details link show` lists it as `can0`, `can1` … . The kernel's
  driver is enough; no Kvaser software is needed.
- **Kvaser Leaf v3** (USB `0bfd:0117`): the kernel's `kvaser_usb` knows it from **Linux 6.9**
  on. Ubuntu 24.04's original kernel (6.8) is too old: use its HWE kernel. Older kernels:
  Kvaser's own SocketCAN driver package for that kernel, or Kvaser's linuxcan (CANlib for
  Linux) with the python-can backend (below). linuxcan blacklists `kvaser_usb`: with it the
  adapter has no `can0`.
- The kernel's CAN modules (`can`, `can_raw`, `can_dev`; on Ubuntu `kvaser_usb` is in
  `linux-modules-extra-$(uname -r)`). The service units of ser2netweb allow CAN sockets
  (`RestrictAddressFamilies=… AF_CAN`) and load no module themselves
  (`ProtectKernelModules=`): an adapter's driver loads when it is plugged in; `can_raw` with
  `sudo modprobe can_raw` (at boot: `echo can_raw | sudo tee /etc/modules-load.d/can.conf`)
  if the health report says CAN sockets can't be opened. A unit copied by hand before 3.2
  lacks `AF_CAN`: copy the new one.
- **Changing the bit rate** needs root rights (`CAP_NET_ADMIN`), which ser2netweb doesn't
  have: the optional root helper, or systemd-networkd, see
  [The bit rate on Linux](#the-bit-rate-on-linux). Without either, ser2netweb uses the
  adapter as it is set up and shows its settings.
- The snap needs `sudo snap connect ser2netweb:can-bus`; it can't change the bit rate (no
  helper in the snap). Docker: see [Docker](#docker).

### Windows (Kvaser CANlib through python-can)

- **Kvaser Drivers for Windows** (CANlib), from Kvaser. ser2netweb opens the adapter with
  python-can's `kvaser` interface (the backend `pythoncan`, which `auto` means on Windows).
- **python-can**: inside the Windows executable (and so in winget, Scoop and Chocolatey);
  a pip install needs `ser2netweb[can]`.
- The form lists the CANlib channels with their serial numbers and marks virtual ones and
  channels another program has open. A Leaf is best picked by its serial number: CANlib's
  channel numbers can move when an adapter is plugged in again.
- **Another program on the same channel** (CanKing, a CANlib tool): CANlib lets several
  programs open one channel and gives the bit rate and the modes to the first one only
  (*init access*); what a later one sets is silently ignored. ser2netweb then says that its
  bit rate or listen-only mode did not take (see
  [Troubleshooting](#windows-another-program-has-the-kvaser-channel)). Frames another program
  sends on the channel show in the trace as sent by *another program*.
- **Modes for driver tests** (see [Setting up a bus](#setting-up-a-bus)) through CANlib:
  *CAN FD non-ISO* (the channel opened in CANlib's non-ISO mode, where CANlib says the
  channel has it), *classic DLC 9 to 15* (a frame is sent with its DLC; a received one is
  always kept), *triple sampling* on classic CAN (CANlib's three samples per bit, at every
  bit rate, CANlib's 62 and 83 kbit/s presets at the 62.5 and 83.333 kbit/s they run; read
  back: a device that keeps one sample, or refuses three where it takes the same timing
  with one, is said so and the mode is then greyed out for it, and a bus that asks for it
  opens without it; while another program has the channel on bus, one sample is put down
  to that program's settings, not to the device), and *transmitter delay compensation*
  left to the driver or *auto*: the Kvaser adapter compensates the delay itself, and
  CANlib takes no TDC values (a `tdco` given is said to be unused). CANlib has no setting
  for *loopback*, *presume acknowledgement*, *manual* TDC or TDC *off*: those are refused
  with that reason, as is triple sampling on CAN FD; a bus whose stored settings ask for
  loopback anyway opens without it and sends nothing, as what it sent would go onto the
  bus. Other python-can interfaces (PCAN, Vector, …) get none of these modes, not even TDC
  *off* (python-can passes no TDC setting on, so the adapter keeps its own), and a bus of
  theirs stored with loopback sends nothing either.
- Lending the adapter over USB/IP needs a Linux host; on a Windows host share it by hand
  with [usbipd-win](https://github.com/dorssel/usbipd-win).

Other adapters through python-can (PCAN, Vector, IXXAT, gs_usb, SLCAN serial adapters …)
work on any system python-can supports them on; listen-only works only for interfaces with
a silent mode of their own (for the others the bus must take part). A Vector, IXXAT or neoVI
device picked from the list is opened by its serial number (IXXAT: its hardware ID), so the
right one of several opens. An SLCAN adapter runs CAN FD with a data bit rate of 2 or
5 Mbit/s; an interface that opens without CAN FD says so in the log and on the bus's page.
Among python-can's interfaces, only Kvaser's CANlib tells the error state, the error counters
and the settings it runs. The **simulated bus**
(backend `sim`) needs no hardware and follows the CAN rules (arbitration, acknowledgement,
error counters, bus-off): good for trying the pages and clients.

### The optional packages

| Package | What for | In it already |
|---|---|---|
| python-can | adapters without a Linux driver: Kvaser on Windows (CANlib), PCAN, Vector, …; writing Vector BLF files (they are read without it) | the standalone executables (Windows, Linux), the `.deb` / `.rpm` and the APT / DNF repositories, winget, Scoop, Chocolatey, the AUR's `ser2netweb-bin`, the snap, the Docker image |
| cantools | ARXML, KCD and SYM databases (DBC files need nothing: ser2netweb reads them itself) | the same |

pip / pipx: the extras `ser2netweb[can]`, `ser2netweb[dbc]`, or `ser2netweb[all]`. A source
checkout: `requirements/optional.txt`. The Homebrew formula and the distribution recipes of
`packaging/` don't bring them (SocketCAN adapters need neither). `ser2netweb --about` lists
both and says how to add a missing one to your install.

## Setting up a bus

**CAN → Add CAN bus** (admins). The form:

![A CAN bus's form: the adapter and the bit timing, with the modes for driver tests and TDC](screenshots/can-07-bus-form.png)

It starts with the essentials (the name, **Enabled**, the adapter, the bit timing and *Listen
or take part*); the other parts are folded sections, each with a line saying what is in it and
a badge such as *2 changed*: how many of its settings differ from a new bus's. *Lending*
shows only for a SocketCAN adapter, and a field the browser finds invalid opens its section.
On a screen 1100 px or wider an index beside the form leads to each section; from 721 px
on, the buttons stay at the bottom of the window (3.11.0).

- **Adapter.** *Adapters on this computer* lists what is plugged in now (Linux: the CAN
  interfaces with make, driver and USB serial number; Windows: the CANlib channels; always
  the simulated bus); picking one fills the fields. A Linux interface name (`can0`) can
  change when adapters are plugged in another order: the **USB serial number** (or the
  **USB port**, `1-2.3`) finds the same adapter whatever it is called; with two adapters of
  the same kind, one of these tells them apart. For an adapter with several channels add
  `:N` (`014244-27449:1`, or `1-2.3:1` for the port): channel N, counted from 0. Without it the
  channel is found by the interface name, and by the first channel once that name belongs to
  another adapter (the log says so). To lend an adapter whose serial number has `:N`, give its
  USB port too.
- **Bit timing.** The bit rate (5 kbit/s to 1 Mbit/s), **Classic CAN** or **CAN FD** with the
  data bit rate (up to 15 Mbit/s; the Leaf v3 goes to 8), and the restart time after
  bus-off (100 ms; 0: only by hand). *Advanced bit timing*: sample points, SJW (up to 128),
  the time quantum (up to 1 ms) and segments (up to 256 quanta each) of both phases, whose
  bit rate is checked as the bit rate is, one shot (a frame nobody acknowledges is not tried
  again), *Report every bus error* (berr-reporting; an adapter whose driver lacks it, an
  MCP2515 for one, is set up without it), and **Set the adapter's bit timing and
  modes**: untick it and ser2netweb never changes the adapter, it only reads what it runs
  (`bus.manage`).
- **Modes for driver tests** (in *Advanced bit timing*): when a CAN driver is under
  test (an STM32 FDCAN, NXP FlexCAN, Bosch M_CAN, MCP2518FD …), so the bench adapter
  matches what the device runs or provokes its corner cases. Each is off by default, which means *not asked for*: existing buses and API calls
  keep their meaning.

  | Setting (`bus.…`) | `ip link … type can` | What it does |
  |---|---|---|
  | **Classic DLC 9 to 15** (`cc_len8_dlc`) | `cc-len8-dlc on` | a classic frame of 8 bytes may carry a DLC of 9 to 15, received and sent as such (else a frame sent with one is refused, `raw-dlc-off`, instead of going out as DLC 8) |
  | **Loopback** (`loopback`) | `loopback on` | what the adapter sends comes back to it, and nothing goes onto the bus (a test of the adapter alone) |
  | **Presume acknowledgement** (`presume_ack`) | `presume-ack on` | a frame nobody acknowledges counts as sent: a lone node keeps going instead of going error passive |
  | **Triple sampling** (`triple_sampling`) | `triple-sampling on` | three samples per bit (classic CAN at low bit rates) |
  | **CAN FD non-ISO** (`fd_non_iso`) | `fd-non-iso on` | CAN FD frames in the format before ISO 11898-1:2015 (Bosch's, without the stuff count in the CRC), for older controllers; needs CAN FD. An ISO and a non-ISO node destroy each other's CAN FD frames with CRC errors |
  | **Transmitter delay compensation** (`tdc_mode`: empty, `auto`, `manual`, `off`; `tdcv`, `tdco`, `tdcf`) | `tdc-mode …`, `tdcv N tdco N tdcf N` | the CAN FD data phase above about 1 Mbit/s samples its own bits late by the transceiver's loop delay; TDC moves the sample point by it. Empty: the driver decides (Linux turns it on in auto mode where the data prescaler is 1 or 2); `auto`: the controller measures the delay, with `tdco` (and `tdcf`), or without `tdco` (0), which the driver then computes (Linux puts it at the data sample point, and refuses auto without `tdco` where the data prescaler is above 2); `manual`: `tdcv` and `tdco` as given; `off`. `tdcf` goes with a `tdco`. The values count CAN clock periods (the kernel's "minimum time quanta"; with a data prescaler of 1 those are the data phase's time quanta), 0 to 127 unless the adapter reports its own limits. Needs CAN FD (Linux 5.16, iproute2 5.16) |

  An adapter that can't do one refuses it with the reason, before anything changes: the
  form and the Settings tab grey it out (from the modes the driver reports, Linux 6.0 and
  later; TDC also where the interface reports no TDC limits, as Linux 5.16 and later do
  for a driver that has TDC; through python-can a Kvaser channel's from CANlib, see
  [Windows](#windows-kvaser-canlib-through-python-can), and none for the other
  interfaces), and a bus that asks for it anyway runs without it, with the reason as its
  status warning (`settings.warning`). The bus's status shows what the adapter really runs
  (`settings.actual`, read back from the kernel: the modes and the TDC values; in auto mode
  the measured `tdcv` is in `link.detail.tdc`; through CANlib what it tells), and
  `settings.differs` tells when it is not what was asked for. The simulated bus has them
  all: loopback, presume-ack, non-ISO and cc-len8-dlc behave as on a real bus, triple
  sampling and TDC are taken and change nothing. Switching CAN FD off also takes non-ISO and
  TDC back to not asked for, and a change of the TDC mode the values it can't have (`tdcv`,
  `tdco` and `tdcf` for the driver's choice and off, `tdcv` for auto), unless the change
  names them (the form and the Settings tab, a PATCH, `PUT .../settings`, the stream).
- **Listen or take part** — the choice that matters most, and the form makes you pick one:
  - **Listen only** — the adapter never acknowledges and never sends. Safe on any bus: the
    other nodes don't notice it. Nothing can be sent.
  - **Take part in the bus** — it acknowledges every frame it receives, sends error frames,
    and may send when transmission is on.

  **On a bench with one target**, this decides whether the target works. A CAN frame counts
  as sent only when at least one other node acknowledges it. With the adapter listening
  only, a target that is alone on the bus gets no acknowledgement, sends each frame again
  and again and goes error passive (its transmit counter stops at 128, so it never goes
  bus-off): the trace then shows error frames and not one valid frame. With the adapter
  taking part, the same target works — but only because the adapter acknowledges it: a node
  that "works only with the analyzer attached" has no other partner on its real bus. The
  Diagnosis tab says which case it sees. A bus stored without a choice (an API call, an
  old file) listens only.
- **Transmission.**
  - **Frames may be sent** (off by default): by operators on the bus page, by REST and stream
    clients with an operator token, and by the network services that may send. With the
    adapter listening only, nothing can be sent whatever this says.
  - **Identifiers that may be sent**: blank = all; hex identifiers and ranges, a 29-bit one
    with a trailing `x`: `100-1FF, 7DF, 18DA0000x-18DAFFFFx`. Anything else is refused
    (`id-not-allowed`).
  - **Rate limit**: frames per second per client (0: none).
  - **Operators may change the bit timing** (else admins only).
  - *More transmission settings*: how long a frame may wait before it is given up
    (`max_age_ms`, 2000), the frames inside the adapter at a time (`window`, 1 to 8, 4), the
    bus time a client sending alone may have inside the adapter (**Burst for a lone sender**,
    `burst_ms`, 0 to 50 ms, 8; only on an adapter that confirms each frame; at most 32
    frames, and with SocketCAN at most the interface's `txqueuelen`, 10 by default:
    `ip link set can0 txqueuelen 32` lets a whole burst in; 0: the window alone, as before
    3.12.0), how
    long without a confirmation before the path counts as stuck (`stuck_ms`, 300), the frames
    one client may have waiting (`session_queue`, 1000), the bus load above which generated
    traffic (periodic frames, the load generator, the rest-bus simulation) waits
    (`max_load_percent`, 0: never), the longest lock (`locks.max_minutes`, 240).
- **Network services** (socketcand, SLCAN, cannelloni, pcapng), each off, see
  [Network services](#network-services). **Lending the adapter (USB/IP)**: see
  [Lending](#lending-the-adapter-over-usbip). **Signals**, **Alerts**, **MQTT**: see
  [Signals …](#signals-rest-bus-simulation-alerts-mqtt). **Recording**: how many recent frames
  the server keeps for the trace and its download (100 000).

The form warns (it doesn't refuse) when transmission is on while the adapter only listens,
and when the adapter takes part without transmission: it still acknowledges every frame.

**Sending is refused with a reason**, each frame on its own: `stopped`, `listen-only`,
`tx-disabled`, `not-allowed` (a viewer), `locked`, `id-not-allowed`, `fd-on-classic-bus`,
`raw-dlc-off` (a DLC of 9 to 15 on a bus without cc-len8-dlc), `bad-frame`, `bad-length`,
`rate-limit`, `queue-full`; afterwards `expired`, `flushed` or `failed`. The result of a
sent frame is `sent` with its sequence number and time stamps.

**Locks.** An operator takes the **transmit lock** (only their sessions may send; others'
waiting frames are refused with `locked`) and/or the **settings lock** (only they may
change the bit timing), for some minutes and with a note everybody sees (Transmit tab,
`ser2netweb-can lock`, the REST API). A lock ends by itself at its time, also when the bus is
restarted meanwhile (a restart of ser2netweb itself ends it); admins may break
one. The holder is a person: the account of a browser or of a personal access token (they
share a lock), or `api-token:NAME` for an admin-issued token.

**Live and default.** A bus's changes apply at once and are **live**, as a mapping's
([Live and default settings](user-guide/live-settings.md)): the form (**Apply**),
start and stop, the periodic list, its databases, and the bit timing and modes set on the
running bus (the **Settings** tab, the *Bit timing* tab's *Apply while the bus runs*,
`ser2netweb-can set`, `PUT .../settings`, the stream's `settings`), which no longer last
only until the bus starts afresh. `config.json` keeps the bus's **default**, what the next
start of ser2netweb runs. The list and the bus's page show a **Live change** badge (a bus deleted
live: a greyed **Deleted live** row, its folder with its databases and replays kept), the
form and the page the **Differences from the default**; an admin keeps the change with
**Save as default** (or the form's **Apply and save as default**) or drops it with **Back
to default**, after which a bus whose settings were set live starts afresh with the
default ones. A database file detached live stays while the default attaches it (the
DELETE's answer says `"kept": true`), and goes once neither does. The settings panel stays an operator's where the bus allows it; saving the
bus as default needs an admin, as its edits.

## The bit rate on Linux

Changing a SocketCAN interface's bit timing or modes, restarting it after bus-off and
dropping its transmit queue need `CAP_NET_ADMIN`. ser2netweb runs unprivileged, so it
asks the **helper**; without one it can only use the interface as it is.

### The root helper

`ser2netweb-helper.service` is a small root service (off by default) that does those few
things for ser2netweb, for the interfaces an admin lists, and nothing else.

- **Installed** by the `.deb` / `.rpm` (and the APT / DNF repositories) as
  `/usr/lib/systemd/system/ser2netweb-helper.service`, not enabled. A source checkout in
  `/opt/ser2netweb`: `packaging/systemd/ser2netweb-helper.service`; the standalone binary in
  `/usr/local/bin`: `packaging/systemd/ser2netweb-helper-standalone.service` (copy it as
  `/etc/systemd/system/ser2netweb-helper.service`). The helper is the same program
  (`ser2netweb helper`, or `python3 -E -s -m ser2netweb.helper` from a checkout).
- **The allow-list** `/etc/ser2netweb/helper.json` (root's, writable by nobody else; missing
  or broken: nothing is allowed; read again for every request). An entry names an interface,
  a USB serial number, or both:

  ```json
  {"can": [{"interface": "can0"}, {"usb_serial": "012345"}],
   "max_rcvbuf": 8388608}
  ```
  Example: [`packaging/can/helper.json`](../packaging/can/helper.json) (packages:
  `/usr/share/doc/ser2netweb/examples/helper.json`).
- **Enable it:**
  ```bash
  sudo install -d -m 0755 /etc/ser2netweb
  sudoedit /etc/ser2netweb/helper.json          # the interfaces it may set up
  sudo systemctl enable --now ser2netweb-helper
  journalctl -u ser2netweb-helper               # every request, with the pid and uid that asked
  ```
- **What it may do**, for an allow-listed interface: set the bit timing and modes (down,
  `ip link set … type can …`, up; the modes for driver tests are named only to switch one
  on, or off where it is on, and the TDC values are passed as checked whole numbers;
  TDC off is named only where the kernel reports TDC; what the adapter lacks is refused
  before the interface goes down, and an `ip` too old for an option, such as `tdc-mode`
  before iproute2 5.16, is named as such), restart it after
  bus-off, drop its transmit queue (down + up), and raise the receive buffer of
  ser2netweb's own CAN socket (up to `max_rcvbuf`, 8 MiB). It also blinks an adapter's LED
  (`ethtool --identify`) for the bus page's **Blink
  its LED** and `POST /api/v1/can/buses/{id}/identify` (operators). With the
  drop-in of [Lending](#lending-the-adapter-over-usbip) it also lends allow-listed USB
  devices. It listens on `/run/ser2netweb/helper.sock` (0660, group `ser2netweb`) and
  answers root and the account `ser2netweb` only. It runs with `CAP_NET_ADMIN` and nothing
  else, in a tight sandbox (`systemd-analyze security ser2netweb-helper`).

**Without systemd** (a pip or virtual-environment install, a quick try): run the helper by
hand as root, from the same install, for the account ser2netweb runs as. Its defaults are the
account and group `ser2netweb` of the packages; name yours with `--user` and `--group`:

```bash
sudo ~/venv/bin/ser2netweb helper --user "$USER" --group "$(id -gn)"
```

It stays in the foreground (Ctrl+C stops it) and listens on the same socket
(`/run/ser2netweb/helper.sock`, made when missing); `--allow FILE` names another allow-list,
which must still be root's and writable by nobody else. Keep this to a computer of your own:
root then runs code from a folder your account can change, which the systemd units avoid
(their program is root's).

With the helper running, the bus page's settings, `ser2netweb-can set` and the python-can
interface change the bit rate live, and a re-plugged adapter gets the bus's settings again.
On a busy bus the larger receive buffer matters: through Linux 6.17 the kernel's default
limit (`net.core.rmem_max`) holds only a few hundred frames, roughly 25 ms at 20 000
frames/s; without the helper, raising that sysctl does the same.

### systemd-networkd

Without the helper, let systemd-networkd set the interface up whenever it appears:
[`packaging/can/80-can.network`](../packaging/can/80-can.network) (packages:
`/usr/share/doc/ser2netweb/examples/80-can.network`) has the bit rate, sample point,
restart time and bus-error reporting, and CAN FD and listen-only as comments.

```bash
sudo cp 80-can.network /etc/systemd/network/80-can.network   # edit [Match] and the rates
sudo systemctl enable --now systemd-networkd
sudo networkctl reload && sudo networkctl reconfigure can0
ip -details link show can0                                    # what the adapter runs
```

Then give the bus the same settings in its form (bit rate, FD, listen only or take part,
restart time, bus-error reporting: the form has it on, `ip link` off unless
`berr-reporting on` is given), or untick **Set the adapter's bit timing and modes**:
otherwise the bus page says that the adapter runs other settings than wanted. Don't use
networkd and the helper for the same interface. By hand, once:
`sudo ip link set can0 type can bitrate 500000 restart-ms 100 && sudo ip link set can0 up`.

### Docker

A SocketCAN interface belongs to the host's network: the container sees it only with
`network_mode: host` (`--network host`). The image has python-can and cantools. The helper
is not used with Docker: set the bit rate on the host (systemd-networkd or `ip link`), and
ser2netweb in the container reads it. Lending needs the helper and is not available from a
container. More in [DOCKER.md](DOCKER.md#can-buses).

## The pages

**CAN** in the top bar: the buses with their state, adapter, bit rate and mode, frames per
second and load, error state with the counters, and clients; Start / Stop (operators) and
Open on the row, and a **More** menu with Restart (operators), Edit and Delete (admins;
3.11.0, as a mapping's row on the dashboard); a bus with a live change has its badge, with
*Save as default* and *Back to default* in the menu for admins, and a banner counts the
buses' live changes. A
bus's page links its **Change history**: the configuration's versions that changed it, the
differences, and *Restore as it was* (admins; a live change, without its MQTT passwords:
[guide](user-guide/change-history.md)). `/can/bittiming` is the bit-timing calculator,
`/can/timeline` the serial + CAN timeline (operators). An operator blinks an adapter's LED
with **Blink its LED** on its bus's page when the adapter can (`POST
/api/v1/can/buses/{id}/identify {"seconds": 5}`; a Kvaser through CANlib, or, on Linux
through the helper, an adapter of the `kvaser_usb` driver from Linux 6.17; the button is not
there for other SocketCAN drivers, and an older kernel can't blink it).

![The CAN buses: two adapters on one simulated bus, and a stopped one](screenshots/can-01-buses.png)

A bus's page has a header that follows the bus every 2 seconds (state, *On the bus*: the
error state, error counters, frames per second in and out, bus load, frames in and out,
**Lost**, bit rate and mode, clients) with banners for what needs attention (adapter
missing, lent out, bus-off, error passive, a stuck transmit path, settings that differ
from the wanted ones, locks, the diagnosis's worst finding, active alerts, a running
simulation or job). **Connect from your PC** has the lines to copy for this bus and this
server: the client's install line, the server and token variables, `dump`, `send`, the Kvaser
and vcan bridges, Wireshark, python-can, and the recipes of the enabled services. Its tabs
come in four groups (3.10.0): **Live** (what the bus carries now), **Record** (what was kept
of it), **Sending** (what this node sends) and **Setup** (the bus itself); ← and → go
through all of them, across the groups. Who sees a tab is in the table (a viewer has no
**Sending** group):

| Group | Tab | Who | What |
|---|---|---|---|
| Live | **Trace** | everybody | the frames live, newest at the bottom (the page keeps the newest 20 000): pause, clear, an identifier filter (`123, 7E0-7EF, 18DA00F1x, 100/700`), error frames and own frames on or off, the time as time of day, since the first frame, since the frame before or since the same identifier before; error frames in words; a click shows everything of a frame (and its signals). *Save what is shown* (candump, CSV) and *Download the bus's recent frames* (candump, Vector ASC, CSV, PEAK TRC, pcapng) |
| Live | **Identifiers** | everybody | one row per identifier: count, rate, period min/avg/max, last data with the bytes that changed lit up, last seen; *silent* when one that came steadily for 10 s or more is overdue (not the answers to a request, nor a short test run) |
| Live | **Signals** | everybody (sending: operators; databases: admins) | the bus's databases, the decoded values with units and small plots (a crosshair reads a value off a plot: point at it, or focus the plot and use ← → Home End), sending a message by its signal values |
| Record | **Recording** | everybody (captures, deleting: operators; the continuous trace: admins) | the bus's files on the server (download, delete), the flight recorder's export of its recent frames, captures with their triggers, the continuous trace; see [Recording](#recording) |
| Record | **Replay** | operators | a recording or a log file of yours played into the bus: speed, loops, a window, identifier filter and remapping, step mode, pause |
| Record | **History** | everybody (the frames themselves: operators) | the bus's traffic history: its sessions and recorded frames, search, downloads; see [The History tab](user-guide/traffic-history.md#the-history-tab) |
| Record | **Log** | everybody | the bus's log (`logs/can/<bus id>.log`, 3.8.0): starts, stops and restarts, settings applied live or not, its services, signals and lending, errors; newest first, its last 1000 lines, refreshed every 5 s while the tab is shown |
| Sending | **Transmit** | operators | one frame with its result in plain words (on a bus with cc-len8-dlc: with a DLC of 9 to 15); the periodic list; **Flush** (drops what waits, and the adapter's own queue: on Linux through the helper); **Restart after bus-off**; the transmit and settings locks |
| Sending | **Simulation** | operators | the rest-bus simulation of a database's nodes |
| Sending | **Tools** | operators | the driver test tools as jobs: progress, cancel, results (JSON, CSV) |
| Setup | **Settings** | admins (operators when allowed) | bit rate, FD and data rate, sample points, restart time, listen only / take part, one shot, the modes for driver tests and TDC (greyed out where the adapter lacks them), live: a live change of the bus, without starting it afresh; kept with *Save as default* (admins) |
| Setup | **Bit timing** | everybody | the calculator, with the adapter's own limits when it reports them; the result set on the running bus at once (*Apply while the bus runs*: admins, operators where the bus allows it) or put into the bus's settings, which starts it afresh (*Apply and start the bus afresh*: admins); the bit-rate scan |
| Setup | **Diagnosis** | everybody | what is most likely wrong, worst first, with what to try; this computer's CAN health report |
| Setup | **Clients** | everybody | who is connected: pages, stream clients, service clients, jobs, with what they received, lost, sent and had refused; each service's state and address |
| Setup | **Lending** | when the bus may be lent | take, extend and give back the lease, the attach commands |

![The Identifiers tab: count, rate, period and the last data of each identifier](screenshots/can-03-identifiers.png)

## From developer PCs: shared and exclusive mode

There are two ways to use the lab's adapter from a developer PC, and neither alone gives
everything a locally plugged adapter does.

- **Shared mode** (the default): ser2netweb keeps the adapter and fans the bus out. Many
  people at once, with roles, locks and the audit log; the PC reaches the bus through the
  browser, `ser2netweb-can`, python-can, a local vcan or Kvaser virtual channel, or a
  network service.
- **Exclusive mode** (lending): the adapter's USB connection is moved to one PC with
  USB/IP for a while; there it looks plugged in, with the vendor's own driver and tools.
  Meanwhile the bus is stopped on the server and nobody else sees it.

| | Shared mode | Exclusive mode (lending) |
|---|---|---|
| Who | many PCs and people at once | one PC, for a lease of some minutes |
| What the PC has | the bus through ser2netweb | the USB adapter itself |
| Kvaser driver, CanKing, CANlib programs | through a Kvaser virtual channel (Windows), if the program can open virtual channels | as with a local adapter |
| CANlib programs that open no virtual channel (many vendor flash tools), J2534 / RP1210, Kvaser's device tools | no | as with a local adapter (not tested yet) |
| Bit rate, bus on/off, restart after bus-off | through ser2netweb (the Settings tab, `ser2netweb-can set`, the python-can interface), the same for everybody, under the settings lock; not through `ip link` on the vcan or a tool's bus-parameter dialog | the tool's own way |
| Time stamps | the server's and the adapter's in the stream, the python-can interface, pcapng and the trace; programs on a local vcan or virtual channel see the arrival time there | as local |
| A frame's result, error counters, bus state | through the python-can interface, `ser2netweb-can` and the pages; the local vcan always looks healthy (the bus's error frames are written into it), Kvaser virtual channels get error frames without details | as local |
| Per-frame single shot with its result, device bus statistics, CANlib object buffers | no (one shot is a setting of the whole bus) | as local |
| Tight transmit timing | a tool's own timers get the network's jitter; steady periods come from periodic jobs on the server (python-can's `send_periodic`, the periodic list: absolute deadlines, no drift), and the bridges carry small gaps along | as local, plus USB/IP over the network |
| The server's monitor and other users meanwhile | yes | no: the bus is stopped while lent |
| Firmware update of the adapter | no | not supported: plug it in locally |
| Server | Linux or Windows | Linux with the helper; a Windows host: usbipd-win by hand |
| Developer PC | anything with a browser; the client on Windows, Linux, macOS | Linux (root, `vhci-hcd`, a kernel that knows the adapter: 6.9 for a Leaf v3) or Windows (usbip-win2); no macOS client |
| On the network | HTTPS and a token for the stream; the plain services have no password | USB/IP has no encryption and no authentication: the LAN, or an SSH tunnel |

Neither mode can do the physical part (wiring, termination, a scope, re-plugging the
adapter), take the network's round trip out of a reaction (measurements stay exact: the
time stamps are taken next to the adapter), or give one person the vendor stack while
others and the server's monitor keep watching. A bus-off can't be provoked from the
adapter either: the Leaf v3 does not generate error frames (a fixture that shorts CAN-H to
CAN-L does).

## Access tokens

The client, the python-can interface and scripts sign in with a token. Make your own under
**Settings → Access tokens** (shown once): it acts as you, with your role as it is now and
at most the role you give it, and the audit log and the locks name you. A *viewer* token
watches; starting and stopping a bus, sending, locks, flushing, adding periodic frames, the
tools and a lease need *operator*; changing the bus settings needs admin, or operator where
the bus allows it; creating, editing and deleting buses and storing databases need admin.
Admins can also issue named tokens (**Settings → REST API token → More tokens**), which act
as `api-token:NAME`. Send a token as `Authorization: Bearer <token>`; over plain `http://`
it travels readable, so use HTTPS on a network you don't trust. An admin can switch the
accounts' own tokens off (the switch at the end of *Access tokens*): they are kept, but the
client and open streams get 401 `personal access tokens are switched off` until they are
switched on again, and an adapter lent with one of them [goes back](#when-a-lease-ends).

## Client recipes

The client package **`ser2netweb-can`** is in this repository,
[`clients/ser2netweb-can`](../clients/ser2netweb-can/README.md), under the **MIT licence**
(the server is AGPL-3.0 or commercial), so that it can go into any test software. Python
3.9 or later; it needs only `websockets` (python-can for the python-can interface and the
Kvaser bridge):

```bash
pip install "ser2netweb-can[python-can]"
# or from a checkout: pip install "./clients/ser2netweb-can[python-can]"
export SER2NETWEB_URL=https://lab-pc:8080 SER2NETWEB_TOKEN=s2n_...
```

The URL is the admin UI's, as the browser shows it. Its README has every command, option
and setting; the recipes below are the common ones. `lab-can` stands for the bus's name.

### ser2netweb-can

```bash
ser2netweb-can buses                                  # the server's buses
ser2netweb-can status lab-can
ser2netweb-can dump lab-can --filter 7E8:7F8          # candump -L lines; --format json
ser2netweb-can send lab-can 123#DEADBEEF 18DAF110#0201050000000000
ser2netweb-can send lab-can 123#1122334455667788_C    # the DLC 12: a bus with cc-len8-dlc
ser2netweb-can set lab-can --bitrate 250000           # needs the right to change it
ser2netweb-can set lab-can --cc-len8-dlc --fd-non-iso --tdc-mode auto --tdco 15
ser2netweb-can lock lab-can --minutes 30 --note "flashing the ECU"
```

`set` also takes the modes for driver tests, each with its way back: `--fd-non-iso` /
`--iso`, `--cc-len8-dlc` / `--no-cc-len8-dlc`, `--loopback` / `--no-loopback`,
`--presume-ack` / `--no-presume-ack`, `--triple-sampling` / `--no-triple-sampling`,
`--tdc-mode auto|manual|off|default` with `--tdcv`, `--tdco`, `--tdcf`; a mode the adapter
lacks is refused with the reason (exit status 1). `dump` shows a received DLC of 9 to 15
as can-utils does (`123#1122334455667788_C`, a remote request's `123#R8_C`), as does the
Trace tab's *Save what is shown* as candump.

It reconnects by itself and asks for the frames it missed (after a restart of the bus, all
the new run still has: its frames are numbered from 1 again); what it could not get is
reported, never left out. A `dump` or `pcap` the server ends for good (the token revoked,
the bus deleted) ends with exit status 3.

### python-can

The python-can interface `ser2netweb` (installed with the client):

```python
import can
bus = can.Bus(interface="ser2netweb", channel="lab-can")   # url, token: the variables above
```

Filters are applied on the server, `send_periodic()` becomes a periodic job of the server
(at most 256 of a client and 1024 of all clients of a bus; one more is refused, `too-many`),
`bitrate=` / `fd=` / `timing=` change the bus only when you may and when they differ from
what it runs (otherwise opening fails with the reason). `state` reads the bus: `PASSIVE`
means listen only, never *error passive* (`bus.link_state` has the controller's state). A
classic `Message` of 8 bytes with a `dlc` of 9 to 15 carries that DLC, both ways (sent on a
bus with cc-len8-dlc).

Without the client, python-can's own interfaces reach the bus through its
[network services](#network-services):

```python
bus = can.Bus(interface="socketcand", host="lab-pc", port=29536, channel="lab-can")
bus = can.Bus(interface="slcan", channel="socket://lab-pc:3333", bitrate=500000)  # the bus's rate
```

python-can's socketcand interface is classic CAN only; its slcan interface does CAN FD with
`timing=can.BitTimingFd(...)` at a data rate of 2 or 5 Mbit/s (the rate the bus runs: the
service never changes the adapter).

### can-utils, ISO-TP, J1939 and every SocketCAN program (Linux)

Mirror the bus onto a local vcan, both ways:

```bash
sudo modprobe vcan
sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up    # mtu 72: CAN FD
ser2netweb-can attach lab-can --vcan vcan0
candump -e vcan0            # the bus, error frames included
cansend vcan0 123#01        # sent through your session (your rights and locks apply)
```

The bit rate set on vcan0 means nothing; the bus's own is changed with
`ser2netweb-can set`. A classic frame's DLC of 9 to 15 goes both ways
(`cansend vcan0 123#1122334455667788_C`, on a bus that runs cc-len8-dlc).

### Wireshark

```bash
ser2netweb-can pcap lab-can | wireshark -k -i -
```

On Windows, run the pipe in `cmd.exe`: Windows PowerShell 5.1 changes binary data that goes
through a pipe, and Wireshark is usually not on `PATH`:

```bat
ser2netweb-can pcap lab-can | "C:\Program Files\Wireshark\Wireshark.exe" -k -i -
```

(in a PowerShell window, type `cmd` first), or write a file with `-o trace.pcapng` and open
it in Wireshark.

pcapng with `LINKTYPE_CAN_SOCKETCAN` and nanosecond time stamps; Wireshark's CAN, CAN FD,
CANopen, J1939, ISO-TP/UDS dissectors apply. The pcapng service of a bus (port > 0) works
without the client: `nc lab-pc PORT | wireshark -k -i -`. Wireshark 5 drops
`-i TCP@host:port` (still in 4.6); stdin works with both.

### SavvyCAN

SavvyCAN's socketcand connection (classic CAN) to the bus's socketcand service: host
`lab-pc`, port 29536, the bus's name. Or run SavvyCAN on Linux on a vcan from
`ser2netweb-can attach`. (After a break of its connection, `attach` leaves out the bus's frames
that are older than a second and counts them; `--replay` writes them all the same.)

### cannelloni

The bus's cannelloni service (see [Network services](#network-services)) with
[cannelloni](https://github.com/mguentner/cannelloni) on a Linux PC, into its vcan0:

```bash
# UDP: the service sends to the peer set in the bus's form (the PC's IP and port 20001 here)
cannelloni -I vcan0 -R lab-pc -r 20000 -l 20001
# TCP: the service is the server
cannelloni -I vcan0 -C c -R lab-pc -r 20000
```

### slcand (Linux, stock tools)

```bash
sudo modprobe slcan
sudo socat pty,link=/dev/netcan0,raw tcp:lab-pc:3333 &
sudo slcand -o -c -s6 /dev/netcan0 slcan0 && sudo ip link set slcan0 up   # -s6: 500 kbit/s, the bus's rate
```

The pseudo-terminal's link must be under `/dev/`: slcand puts `/dev/` in front of any other
path. The kernel's slcan is classic CAN only.

### Kvaser CanKing (Windows)

The bus as a Kvaser virtual channel, so CanKing and other CANlib programs see it as a
Kvaser adapter:

1. Install the Kvaser driver with its virtual channels and the client with python-can.
2. `python -c "import can; print(can.detect_available_configs('kvaser'))"` lists the
   channels; pick two channels of the same virtual device (all channels of one virtual
   device are one virtual bus).
3. `ser2netweb-can attach lab-can --kvaser-virtual 0` (one channel of the virtual device).
4. In CanKing, open the **other** channel of that device with the bus's bit rate (and data
   rate), and go on bus.

The bridge refuses a channel that is not virtual. The bit rate chosen in CanKing sets only
the virtual channel; the bus's own is changed with `ser2netweb-can set`.

### MATLAB and other CANlib programs

Programs that can open Kvaser virtual channels (MATLAB's Vehicle Network Toolbox with a
Kvaser virtual channel, BUSMASTER, own CANlib code with `canOPEN_ACCEPT_VIRTUAL`) work the
same way, with the limits of the table above: their bit-rate setting does nothing to the
bus, their time stamps are the virtual channel's, error frames come without details, and a
program that opens only physical channels needs exclusive mode.

### Zephyr

Zephyr's CAN driver tests (`tests/drivers/can/host`) and its CANopen flash runner take the
bus from a python-can configuration context. Put one in `~/can.conf` (also `~/.canrc`;
Windows: `can.ini` or `%APPDATA%\can.ini`):

```ini
[lab]
interface = ser2netweb
channel = lab-can
url = https://lab-pc:8080
token = s2n_...
```

```bash
west twister -p <board> --device-testing --device-serial /dev/ttyACM0 -X can:lab -T tests/drivers/can/host/
west flash --runner canopen --node-id 10 --can-context lab
```

The board's console can be one of ser2netweb's serial mappings (a virtual COM port on the
PC: [VIRTUAL-COM.md](VIRTUAL-COM.md)). A program download is many SDO round trips: over a
slow network raise `--sdo-timeout`, and take the transmit lock first
(`ser2netweb-can lock lab-can --minutes 15 --note "west flash"`).

### pytest and other python-can programs

Anything that takes its bus from python-can's configuration (`can.Bus(config_context=...)`,
`CAN_INTERFACE` / `CAN_CHANNEL` / `CAN_CONFIG`, canopen, cantools, udsoncan with python-can,
a pytest fixture) uses the context above. A test that sets the bit rate with
`ip link set can0 …` itself can't do that on a vcan mirror: give the bit rate in the
context (`bitrate = 500000`), which the interface applies when you may, or use
`ser2netweb-can set`.

### labgrid

labgrid has no CAN resource of its own: tests reach the bus through the python-can
interface, and the target's serial console can be a ser2netweb mapping with RFC 2217, as
labgrid uses ser2net for.

## Network services

Each bus can serve four protocols, each off until switched on in its form, each with its
address (127.0.0.1 by default), port, the client addresses that may connect (empty: any),
at most 8 clients (1 to 64), and **Clients may send** (off: read only; on, sending also
needs transmission on for the bus). They have no password: keep them on 127.0.0.1 (an SSH
tunnel) or name the client addresses. A client counts as a person called by its address in
the audit log and the Clients tab; what it sends goes through the bus's transmit policy and
locks like anything else.

| Service | Default port | For | Notes |
|---|---|---|---|
| socketcand | TCP 29536 | python-can's `socketcand`, SavvyCAN, Kayak | raw, BCM, control and ISO-TP modes; `< open NAME >` takes the bus's name, id or adapter; CAN FD frames as socketcand's newer `fdframe` / `fdsend` (no released client reads them yet); optional discovery beacon (UDP 42000, every 3 s) |
| SLCAN | TCP 3333 | python-can's `slcan` with `socket://host:port`, `socat` + `slcand` | Lawicel with the CAN FD extension; `S`, `Y` and one-shot commands never change the shared adapter: they are answered with OK only when they match what the bus runs; `O` / `L` / `C`, filters and time stamps are per connection; no error frames |
| cannelloni | UDP and/or TCP 20000 | cannelloni | UDP sends to one configured peer (`IP:port`) and drops datagrams from anybody else; TCP takes one client; no error frames either way |
| pcapng | TCP, none until set | `nc host port \| wireshark -k -i -` | read only; a port must be given |

A Windows host needs a firewall rule for them ([WINDOWS.md](WINDOWS.md#windows-firewall)).
`ser2netweb-can` and the python-can interface need none of these: they use the server's
own address with a token.

## Lending the adapter over USB/IP

**Exclusive mode, experimental, Linux server.** An operator takes a time-boxed lease of the
bus's USB adapter for their PC; the PC attaches it with a stock USB/IP client and uses it as
if it were plugged in (the Kvaser driver, CanKing, CANlib). ser2netweb does the USB/IP
handshake and the checks; the kernel's `usbip-host` carries the USB traffic, and the helper
binds the adapter to it. While lent, the bus is stopped and shows
"lent to *user* from *address* until *HH:MM*"; when the lease ends the adapter goes back to
its driver and the bus starts again with its settings.

### On the server

1. The [helper](#the-root-helper), with the USB/IP drop-in and the kernel module:
   ```bash
   sudo install -d -m 0755 /etc/systemd/system/ser2netweb-helper.service.d
   sudo install -m 0644 helper-usbip.conf /etc/systemd/system/ser2netweb-helper.service.d/usbip.conf
   echo usbip-host | sudo tee /etc/modules-load.d/usbip-host.conf
   sudo modprobe usbip-host
   sudo systemctl daemon-reload && sudo systemctl restart ser2netweb-helper
   ```
   [`packaging/can/helper-usbip.conf`](../packaging/can/helper-usbip.conf) (packages:
   `/usr/share/doc/ser2netweb/examples/helper-usbip.conf`) lets the helper write the few
   sysfs files of the USB/IP stub; without it lending fails with "Read-only file system".
2. Allow the adapter in `/etc/ser2netweb/helper.json`, as `VID:PID:serial` (hex, as `lsusb`
   shows; `VID:PID` alone allows every one of that kind):
   ```json
   {"can": [{"interface": "can0"}], "usb": ["0bfd:0117:012345"]}
   ```
   The helper takes back an allow-listed device it finds bound to `usbip-host` without a
   lease (at its start and while it runs): don't share such a device with another
   `usbipd`. Nothing
   else may listen on the lending port (`ss -ltnp | grep 3240`).
3. In the bus's form, **Lending the adapter (USB/IP)**: **May be lent**, the address to
   listen on (`0.0.0.0` or the LAN address; 127.0.0.1 works only through an SSH tunnel),
   port 3240, the longest lease (240 minutes), the client addresses that may attach.
   *More lending settings*: how long a lease waits for its client to come back after a
   disconnect (60 s), and whether an attach needs a lease taken through ser2netweb (on; off:
   any allowed address may attach while nobody has it). The adapter to lend is the
   allow-listed USB device at the bus's USB port, else with its USB serial number, else
   the one behind its interface.
4. Take a lease: the bus's **Lending** tab (for the browser's address), or
   `POST /api/v1/can/buses/{id}/lend` with `{"minutes": 30}` (and `"client": "IP"` for
   another address). The answer and the tab have the commands with the lease's own bus id
   (the device's bus id and a random part, `1-2.k3f9a2x7q8m4`). Taking a lease stops the
   bus at once: its users are disconnected.

### Linux client

Root, the `usbip` tool (Ubuntu: `linux-tools-$(uname -r)`; Debian, Fedora, Arch: the
package `usbip`) and a kernel that knows the adapter (6.9 or later for a Leaf v3: the
driver runs on the PC now):

```bash
sudo modprobe vhci-hcd
sudo usbip list -r lab-pc                        # the lease's device, for your address only
sudo usbip attach -r lab-pc -b 1-2.k3f9a2x7q8m4  # add --tcp-port N before attach for another port
ip -details link show                            # the adapter is a local can0 now
sudo ip link set can0 type can bitrate 500000 && sudo ip link set can0 up   # yours to set up
sudo usbip port                                  # the port it is on, then to give it back:
sudo usbip detach -p <port>
```

### Windows client (usbip-win2)

1. Install [usbip-win2](https://github.com/vadimgrn/usbip-win2) from its releases (Windows
   10 1903 or later, signed drivers), and the Kvaser driver.
2. In PowerShell (usbip-win2 0.9.8 attaches without administrator rights; a prompt opened
   before the install has no `usbip.exe` on its PATH, hence the full path):
   ```powershell
   & "C:\Program Files\USBip\usbip.exe" attach -r lab-pc -b 1-2.k3f9a2x7q8m4
   ```
   (`… usbip.exe" --tcp-port N attach …` for another port). The Leaf appears in the Device
   Manager with the Kvaser driver; CanKing opens it as a local adapter. CANlib numbers its
   channels anew: the borrowed Leaf takes a number and the ones after it move up, so pick
   Kvaser channels by serial number (virtual ones by `0:N`, see the adapter list).
3. Give it back: `usbip.exe port`, then `usbip.exe detach -p 1` (the port it showed).
   usbip-win2 attaches again by itself when the connection breaks: a short cable pull
   heals within the lease's reattach time (60 s by default). Once the lease is over (given
   back from the server, timed out), stop those tries with `usbip.exe attach -r lab-pc
   -b <bus id> --stop`; until then the server refuses them and logs it once a minute.

### When a lease ends

It ends when its holder or an admin gives it back (the Lending tab, `DELETE
/api/v1/can/buses/{id}/lend`), at its time, when the PC detached and did not attach again
within the re-attach time (usbip-win2 attaches again by itself after a short network
glitch), at once when the adapter is unplugged, and when lending is switched off or the bus
deleted. A lease also ends within a second once its holder may not hold it any more: one
taken with a personal access token when that token no longer works (revoked, expired, its
account deleted or unable to sign in, the accounts' tokens switched off under *Access
tokens*) or acts below operator, one taken in the web UI when its account is deleted, can't
sign in or drops below operator. Such a lease is held by whatever extended it last (another
token, or the web UI), never runs past its token's expiry (its end says so), and a change
of these that could not be saved ends nothing; the audit record names the token. A PC that
vanished without detaching is noticed by the connection's keepalive within about 30
seconds, and the re-attach time runs from then. The helper keeps an attached lease while
ser2netweb restarts, and ser2netweb takes it over again (not knowing the token it was taken
with: an account's lease then follows its account, as a web UI one does); a lease that was
never attached is lost on a restart. When the server's clock is set, a lease still lasts the
minutes it was taken for, and its shown end moves along.

### Security

USB/IP has **no encryption and no authentication**: after the attach, the PC talks to
kernel code on the server. The lease binds an attach to its address and time and its bus id
keeps other addresses out, but that id is visible on the network. Lend only to trusted
machines on the LAN, or through an SSH tunnel: `lend` on 127.0.0.1, the lease for
127.0.0.1 (`"client": "127.0.0.1"` in the REST request), then on the PC
`ssh -L 3240:127.0.0.1:3240 lab-pc` and `usbip attach -r 127.0.0.1 -b …`.

**Firmware updates are not supported over a lease**: an adapter that re-enumerates during
the update may land on the server's own driver halfway through. Plug it into the PC for
that.

## Diagnosis, bit timing and driver tests

![The Diagnosis tab of a node alone on its bus: nobody acknowledges its frames](screenshots/can-05-diagnosis.png)

- **Diagnosis** (tab, `GET .../diagnosis`): rules over the state, the counters, the error
  frames, the transmit path, the losses and the identifiers, with what to try: nobody
  acknowledges, the lone node, a listen-only partner, different bit rates, a classic node on
  a CAN FD bus, frames stuck in the transmit path, bus-off and bus-off loops, error passive,
  bus errors, frames lost in the adapter, on the computer or by one client, a busy bus,
  identifiers that stop or come and go, settings that did not take, a test mode on
  (loopback, presume-ack); and, once the last minute is clean again, the trouble of the
  minutes before it (an intermittent fault).
- **Health report** (in the Diagnosis tab, `GET /api/v1/can/health`, and the start-up
  log): the kernel against the Leaf v3's 6.9, the CAN modules, modprobe blacklists (Kvaser's
  linuxcan), the USB adapters and their drivers, whether CAN sockets may be opened, the
  helper; on Windows, python-can.
- **Bit timing** (tab, `/can/bittiming`, `GET /api/v1/can/bittiming`): for the Kvaser
  adapters (or the limits the adapter itself reports) and STM32 bxCAN and FDCAN, NXP
  FlexCAN, MCP2515, SJA1000, ESP32 TWAI: every valid setting for a bit rate with its sample
  point and error, the best one, the CAN FD data phase, the register values both ways, and
  what Linux itself would pick. For a data phase above 1 Mbit/s it says that transmitter
  delay compensation must be on and suggests `tdco`: the data sample point in CAN clock
  periods (within the controller's or the adapter's limit), and warns when the data
  prescaler is above 2, where TDC does not work. On a bus's tab the result can be applied two
  ways, each a live change of the bus's settings: *Apply while the bus runs* sets it on the
  running adapter at once, without starting the bus afresh, so its clients stay connected
  (`PUT .../settings`; admins, and operators where the bus allows it), and *Apply and start
  the bus afresh* puts it into the bus's settings as the form's **Apply** does, after which
  the bus starts afresh with it and its clients are disconnected (`PATCH` of the bus;
  admins). Both can take TDC in auto mode with it. The **bit-rate scan** listens at each
  common rate and finds the one the other nodes use (it needs the right to change the
  settings and, on Linux, the helper).
- **Driver test tools** (Tools tab, `POST .../jobs`), each a job of the person who starts
  it, through the bus's transmit policy: `canfdtest` (a host compatible with can-utils'
  `canfdtest -g`), `sequence` (counter check), `id-sweep` (acceptance filters),
  `generator` (cangen-like load, a target bus load, DLC 9..15), `timing-matrix` (bit
  timings in turn, restored after; TDC left to the driver at each CAN FD step),
  `latency` (request to response on the adapter's clock; an estimate where the adapter
  doesn't confirm what it sends), `expect` (byte-exact expected frames, also the first
  10 000 of a log file; the result lists the first 200 `missing`, `different`, `extra` and
  `timing` entries each, and `missing_count`, `different_count`, `extra_count` and
  `timing_count` have the full numbers; without a stimulus the times count from the first
  frame that matches), `responder` (triggered and remote-request replies), `bitrate-scan`. A `canfdtest` or `sequence` that ends before its count is reached
  gives no verdict and says how many frames are missing.

![The Bit timing tab: the settings for 500 kbit/s and a 2 Mbit/s CAN FD data phase, with TDC](screenshots/can-06-bit-timing.png)

## Signals, rest-bus simulation, alerts, MQTT

![The Signals tab: a DBC attached, the decoded values and two plots](screenshots/can-04-signals.png)

- **Databases and signals.** Admins attach DBC files (ARXML, KCD and SYM with cantools) to a
  bus, up to 16 of 16 MB each (Signals tab, `PUT .../databases/{name}`). A file is parsed in a
  separate process with time and memory limits before it is kept. The bus's frames are then
  decoded live (values, units, value names, minimum and maximum, a short history for the
  plots, on which a crosshair shows the nearest value and how long before the latest it
  came, *6.0 s before the latest*: under the pointer, or from the keyboard on a focused
  plot with ← → Home End, Escape hiding it), a traced frame shows its signals, and
  operators send a message by its signal values, with rolling counters and checksums (XOR,
  CRC-8 SAE J1850, CRC-8 AUTOSAR, sum) filled in from the bus's E2E rules. Of a multiplexed
  message the latest value of every page seen is listed; a value sent chooses the page it
  is on, and is refused with the multiplexer value it needs when that is not possible.
- **Rest-bus simulation** (Simulation tab, `.../restbus`): plays chosen nodes of the
  databases: their messages at their cycle times, values changeable live, counters and
  checksums filled in; one job of the operator who starts it, held back above the bus's
  load ceiling, refused while the bus can't send. `signals.autostart` starts it with the bus, or as soon as
  the bus can send (transmission switched on, a lock released), unless a person stopped it;
  other nodes chosen meanwhile start it again. Values set live last until a person stops the
  simulation: the next start begins with the start values.
- **Alerts** (the form's *Alerts*): bus-off, error passive, a silent bus, a missing
  identifier, a signal above, below, outside, inside, equal to or changing, the error frame
  rate; with delays, hysteresis and a cap per minute. A bus-off counts also when the adapter
  has restarted by itself before anybody looked (not with a delay). They are logged and sent as the
  notifications *CAN bus alert raised* and *CAN bus alert over* (Settings → Notifications,
  under *CAN buses*; off until ticked). An alert that was reported ends with a report too: it
  stays raised while its limits are edited and when the bus starts afresh, and it is reported
  over when its rule is removed or the alerts are switched off. Switching a bus off or
  deleting it reports nothing: a bus switched on again goes on with its raised alerts, unless
  ser2netweb was restarted meanwhile.
- **MQTT and Sparkplug B** (the form's *MQTT*, needs paho-mqtt): the frames
  (`<base>/frames/<id>` or batched on `<base>/frames`), the decoded signals
  (`<base>/signals/<message>/<signal>`, at most once per `signals_ms`: the latest values, of a
  multiplexed message those of every page; 0: every 50 ms), the bus's state (`<base>/bus`, retained), and with
  *commands* frames to send on `<base>/send` (answered on `<base>/send/result`, through the
  transmit policy); or the bus as a Sparkplug B edge node with one device per message. A
  command that names a message (on `<base>/send`, or a DCMD) right after an upload, an attach
  or the bus's start waits up to 10 s for the databases to be read, then goes on as usual;
  the commands that come after it wait behind it and go out in the order they came (500 at
  most; one more is refused). A frame to send has its `id` and `data` as text and `fd`, `brs`,
  `rtr` as true or false, as in the REST API; a whole number as `id` or `data` is read by its
  digits as hex (`123` is `0x123`), and the log says so once. Frames a slow broker
  connection can't take are dropped, the oldest first, and counted (`frames_dropped`, in the
  bus's status and in `<base>/bus`). While the broker is away, frames are dropped and counted
  at QoS 0; at QoS 1 and 2 a limited number is kept for the next connection, and what is
  beyond it is dropped and counted. The MQTT passwords are never in an answer of the API. The
  connection settings are those of a mapping's MQTT: [MODBUS-MQTT.md](MODBUS-MQTT.md).

## Recording

A bus's **Recording** tab (everybody) lists its files on the server, exports what the server
keeps of the bus, and (operators) arms captures; admins switch the continuous trace there.
The **Replay** tab (operators) plays a log file into the bus, and `/can/timeline`
(operators; *Serial + CAN timeline* on the CAN page and in the Recording tab) puts CAN buses
and serial consoles on one time line.

**Files.** Every recording of a bus is a file in `traces/can/` in the data directory,
`<bus id>-<name>-<UTC time>[-n].<ext>[.gz]`: candump (`.log`), Vector ASC, CSV, PEAK TRC,
pcapng, and Vector BLF when python-can is installed; any of them gzip-compressed except
BLF. The tab shows each with its format, size, last write and *being written*; anybody may
download one (as it is at that moment, also one being written; recorded in the audit log),
operators delete them (not one being written: stop its recording first). They go with the
bus when it is deleted, and the mappings' trace clean-up leaves them alone. **Retention**, for
all recordings of a bus together, hourly (and at each new file of the continuous trace):
files older than `record.keep_days` go (0: Settings' trace age), then the oldest while they
take more than `record.keep_mb` (1024 MB by default; 0: no limit); files being written or
replayed stay. Below the free-space floor of the traces a recording pauses, and goes on in a
new file once there is room. When the clock is set back, an ASC, TRC or BLF recording goes on
in a new file (their times count from the file's first frame).

**Loss is never silent.** A recording reads the bus through a session of its own; frames it
could not take in time are read from the ring buffer afterwards, and what the ring no
longer had is counted (the capture's *lost*) and written into the file as a comment where
the format has comments (candump `#`, ASC `//`, TRC `;`, pcapng; not CSV or BLF).

**Flight recorder.** What the server keeps of the bus — the newest `record.ring_frames`
frames, the form's *Recent frames kept* (100 000) — as a log file: all of it, the last
seconds, or a range of sequence numbers; only some identifiers (`100-1FF, 7DF,
18DA0000x-18DAFFFFx`) or all but them; error frames, received and sent frames on or off;
gzip; *for python-can* (candump without raw DLC and comments, python-can's CSV columns,
for python-can 4.6's readers). *Download* is for everybody; *Keep as a file on the
server* (operators) makes it one of the bus's recordings.

**Captures** (operators) run on the server as the person who arms them, also when the page
is closed. What starts one: nothing (at once), a frame (an identifier, with a mask, and the
data it begins with, with a mask), an error frame (of some classes, or any), a change of the
bus state (to error warning, error passive, bus-off, error active again, or any), a
signal's value (with a database: above, at least, below, at most, equals, is not, inside,
outside, changes by more than), a text on a serial console (a mapping: plain text or a
regular expression, in what the device sends, what is sent to it, or both; a match in what is
sent to the device names the pattern only, since viewers see a bus's captures and its log; a
regular expression that takes too long on test texts is refused), or *Trigger
now* (`POST .../captures/{job}/fire`). It then writes the seconds before the trigger, taken
from the ring as far back as it reaches (the file says when it had less), and the seconds
after it; or, with something that ends it (the same kinds), up to that and the seconds after
that; with neither, until *Stop*. Limits: at most a day (`max_s`) and 1024 MB (`max_mb`) by
default, how long to wait for the trigger (`arm_timeout_s`), a new file after some MB or
minutes, an identifier filter. A capture is armed once; arm another one for the next event.
Captures, exports kept on the server and replays are jobs of the bus: at most 4 run on a bus
at a time together with the Tools tab's; finished ones are listed for an hour. Only the
person who started one, or an admin, triggers or stops it.

**Continuous trace** (admins; the Recording tab, or `PATCH /api/v1/can/buses/{id}` with
`{"record": {"trace": true, ...}}`): every frame of the bus while it runs, a new file after
`rotate_mb` (64) or `rotate_minutes` (60; 0: by size only), in `format` (candump) with
`gzip`, kept as above. Off by default; switching it or changing its settings does not
restart the bus (only *Recent frames kept* does).

**Replay** (operators): a recording of the bus, or a log file from your computer
(candump, ASC, CSV, TRC, pcapng, pcap, BLF, also `.gz`; up to 256 MB, streamed to the server
and deleted when the replay ends), sent at the file's times as the person who starts it,
through the bus's transmit policy and locks: refused when the bus can't send (not running,
listen only, transmission off, somebody else's transmit lock), ended when that changes;
a frame refused on its own (an identifier the bus may not send, the rate limit) is counted
and skipped; error frames of the file are never sent, and lines that can't be read are
counted. It also ends once whoever started it may not transmit any more (the token revoked,
the account deleted or below operator), as every job that sends does. Speed 0.01 to 1000, loops (0: until
stopped), from and to (seconds of the file), only some identifiers or all but them, *Send
under another ID* (`123=456, 18DAF110x=7E0`), only the frames the file has as received or
as sent, one bus of a file with several, a fixed gap instead of the file's times, or as
fast as the bus takes them (`asap`: the file's times ignored), a gap between loops; step mode
(a frame on *Next frame*), pause, resume, stop. A time range or a session of the bus's
traffic history replays the same way ([Traffic history](#traffic-history)). Frames go at
absolute times (delays never add up); the card shows how many went, how many were late and
how long after their time they were on the bus. A file faster than the bus can take (a high
speed, a lower bit rate) goes out late, at the bus's pace: no frame is dropped for that. Of
a recording still being written it plays what the file had when the replay started (a
compressed or BLF one can be replayed once its file is closed). A
BLF container that unpacks to more than 4 MB ends the file there (no tool writes such: that
is a decompression bomb).

**Serial + CAN timeline** (operators: it shows what is sent to a serial device too, which a
viewer's console does not): CAN buses and serial mappings in one list in time order, each
row with its source; a CAN row shows its message and first signals when the bus has a
database, a serial row the text. *Cross triggers*: a text on a serial console (`HardFault`,
`ASSERT`; plain or a regular expression) marks the CAN side and can start a capture of a bus
(or of every bus of the timeline) whose trigger time is the moment of the text, so it has
the frames before it; a CAN frame, error frame or bus state marks the serial side and,
optionally, writes a note into the mappings' trace files while they are traced. A trigger
fires at most once per second by default. A timeline keeps its newest 100 000 items or
16 MB, which about 30 000 CAN frames take (`max_mb`, up to 512; the oldest go, counted), runs
at most a day, and stays readable after it is stopped until it is removed (the server keeps
the last ended ones, for a day). One user may have 4 running at once, all together 16. *Save as* exports what it keeps
(or a time window, one source) as text, CSV or JSON.

**From a PC:** `ser2netweb-can dump` writes a candump log, `ser2netweb-can pcap -o FILE` a
pcapng file, and `GET /api/v1/can/buses/{id}/pcap` is a live pcapng stream for any token
(`curl -sN -H "Authorization: Bearer $TOKEN" URL | wireshark -k -i -`).

**REST** (`can-record` in `features`): `GET /api/v1/can/buses/{id}/recordings` (the files, the
continuous trace's state, the settings), `GET`/`DELETE .../recordings/{name}`, `DELETE
.../recordings` (all but those being written), `GET .../ring?format=&gzip=&last_s=&after_seq=
&until_seq=&ids=&exclude=&errors=&rx=&tx=&python_can=` (a download; `X-Frames` says how
many), `POST .../recordings` (keep the ring as a file; operator tokens); `GET`/`POST
.../captures`, `GET .../captures/{job}`, `POST .../captures/{job}/fire`, `.../stop`;
`GET`/`POST .../replays` (JSON `{"file": a recording, "speed": 2, ...}` or `"asap": true`, or the log file
itself as the body with `?name=trace.log.gz&speed=2&loops=0&remap=123=456`), `POST
.../replays/history` and `GET .../replays/history/preview` (the bus's traffic history), `GET
.../replays/{job}`, `POST .../replays/{job}/pause`, `resume`, `step` (`{"count": n}`),
`step-mode` (`{"on": true}`), `stop`; `GET`/`POST /api/v1/can/timelines`, `GET`/`DELETE
/api/v1/can/timelines/{id}`, `POST .../stop`, `GET .../items?after=SEQ`, `GET
.../export?format=text|csv|json` (operator tokens only, also for reading).

## Traffic history

Every CAN bus keeps a **traffic history** like every mapping (on by default, 100 MB per bus,
a bounded circular store in `history/c-<bus id>/` of the data directory; sizes, off and
deleting it are an admin's, in Settings → Traffic history and on the bus's History tab).
It is not a recording you start: it is what the bus carried and who did what on it, always,
back to the oldest segment the size keeps. What a CAN bus's history has:

- **Every frame the bus delivered**: frames of the other nodes, error frames, and frames
  other programs of this computer sent through the adapter (a `CAN_RX` record with the
  identifier, the FD / BRS / ESI flags, the data and the adapter side's time stamp).
- **Every frame a session sent**, with the session and what became of it: `ok` (it was on
  the bus; its time is when the transmission completed), `refused` (the transmit policy said
  no: transmission off, listen only, somebody else's transmit lock, an identifier the bus
  may not send, the rate limit, ...), `expired` (not sent within its time), `failed` (in
  flight at a bus-off, a flush, a restart, a lost adapter, or still queued when its session
  closed). Periodic frames are frames of their session, also the beats that fail. A session
  that closes while frames of it are still in the adapter keeps them: they are recorded
  under it when they go, and its close after them (it waits at most 1 s for them, so a view
  of the session may show up to a second of the bus after it ended; a frame that goes even
  later still is its own, after its close). Frames its client still sends after the close
  are not recorded. Refusals are recorded one by one up to
  20 per second and session; beyond that a `tx-refused` event counts them (by refusal, the
  first and last identifier), so a client that may not send can't fill the history. On an
  adapter without transmit confirmations (python-can interfaces other than Kvaser and the
  virtual one; the `adapter` event says `confirms_tx: false`) `ok` means the frame was handed
  to the adapter and its time on the wire is over: whether a node acknowledged it is not
  known.
- **Sessions**: every web page, REST call, native stream, socketcand / SLCAN / cannelloni /
  pcapng client, MQTT bridge and job (replays, captures, driver tests) that uses the bus:
  its kind, user (account or token name), role, address and whether it may send, when it
  opened and closed, why, and its frames in and out, refused (by refusal), expired and
  failed. The audit log has who sent, too: a `can_send` record at once, then one a minute per
  user and address with the number of frames since.
- **What happened to the bus**, each with who did it where a person did and the time it
  happened: started and stopped, the adapter open, missing or failing, the bus state (error active, error warning,
  error passive, bus-off) and the controller's restarts after a bus-off, a restart asked for
  on the page, bit timing and modes set (wanted, what the adapter runs, the warning), transmit
  and settings locks taken, released and expired, a flush, the LED blinked, a lease of the
  adapter over USB/IP begun, extended and ended, replays, captures, exports, driver tests and
  the rest-bus simulation started and ended, and the live settings: the bus created, changed
  (which sections), started, stopped, restarted, deleted, a periodic frame or a database added
  or removed, saved as default, put back to default. A person is named as the bus's sessions
  name them (an account, `api-token:<name>`), with the personal access token they used
  where there was one.

**Loss is never silent.** The hub only queues for the history (its reader thread does
nothing else for it). When that queue (100 000 frames, with those waiting for the history's
memory) is full, the frames that did not fit are taken from the
ring buffer afterwards while it still has them; what it no longer has is a *gap* record with
the number of frames and their sequence numbers. Frames the kernel or the adapter dropped
before ser2netweb saw them (a full socket buffer, an adapter overrun) are a gap too; so is
traffic the history's writers could not keep (the disk, the memory budget shared by all
lines). The History tab shows gaps where they are.

**What it costs.** Measured on vcan with a sender at a steady rate, a periodic frame of the
bus's own every 10 ms and sessions opening and closing (a shared 6-core desktop, the history
on vs off, `tests/can/test_can_history_load.py`): at 1 Mbit/s full load (9000 classic frames of
8 bytes per second, 30 s) every frame was recorded, about 56 KB/s went to disk (6.3 bytes per
frame, compressed 3 : 1), and ser2netweb took about 6 % more of one CPU core. When
ser2netweb itself sends (9000 frames/s from a session), every echo was recorded and the
history's queue peaked at 450 to 700 frames (17 runs). The history's threads let the GIL go
after about a millisecond of their own CPU time while they keep up (not while they are
behind); a single step of theirs (a block's compression, a garbage collection) can still take
several milliseconds, more on a loaded computer. How long a frame takes to reach a session
depends on how busy the computer is: in the median it was the same with and without the
history (about 0.5 ms); the 99th percentile varied from run to run far more than the history
changed it on a loaded machine (from a few to over a hundred milliseconds, with or without
it), and it grows with the history when many busy Python threads share a heavily loaded
computer. 100 MB keep about 30 minutes of a bus at full load, about five hours of one at
10 % load: give a busy bus more (its History tab).

**Replay from the history** (operators, as for replaying a recording): a time range, or one
session, of the bus's history sent to the bus again, through the same replay as a log file's
(above): as the person who starts it, through the bus's transmit policy and locks, refused
when the bus can't send and ended when that changes, listed with the other replays (*Replay*
tab) and paused, stepped and stopped there. On the *Replay* tab, *Replay from the history…*
(or on the History tab, *Replay this range…* for the events shown, or *Replay…* on a
session): from and to (to:
empty for now), or a session number; the frames: all, received ones (`CAN_RX`: other nodes
and other programs of this computer), or those ser2netweb's sessions sent (`ok`); a session
alone sends its own frames. Speed 0.01 to 1000, *as fast as possible* (the recorded times
ignored: at the bus's pace), loops, identifiers. *Preview* counts what would go (frames,
received and sent ones, how long, the identifiers). Frames that never reached the bus
(refused, expired, failed), error frames and frames in a gap are never sent; a remote request
goes with the DLC the history kept (length 0 from a history written before it kept one). The
range ends when the replay starts: its own frames, which the history records too, are never
played again in a later loop. The frames are read from the history as they go (the card's
frame count is an upper estimate until the first loop is over; *Stop* ends it at once, also in
a large range; with several loops, one loop's frames are kept for the next ones when they fit
in 8 MB, about 320 000 classic frames, else every loop reads the history again). The
replay ends with an error when the history drops part of the range meanwhile (its size limit)
or is cleared. It is timed by the steady-clock stamps the history keeps with the frames, so a step of
the computer's clock (forward, back, the first time synchronisation of a computer without a
battery-backed clock) is neither a pause nor a burst; `from` and `to` are the recorded
times. As fast as possible, the gap between loops is kept and the card's lag is how long
after it was handed over a frame was on the bus. The replay is in the bus's history (replay-start / replay-end with the range or session, by whom) and
in the audit log (`can_history_replay`, `can_job_start`, `can_job_end`).

**REST:** `POST /api/v1/can/buses/{id}/replays/history` with `{"from": "2026-12-13T10:00:00Z",
"to": ..., "session": n, "direction": "all" | "rx" | "tx", "speed": 2, "asap": true, "loops":
1, "ids": "...", ...}` (`from` / `to`: RFC 3339, or ns since 1970 as a number or text; `from`
or `session` is needed; operator tokens) answers like a recording's replay (`result.source`:
`history`); `GET .../replays/history/preview?from=&to=&session=&direction=&ids=&exclude=`
(operator tokens). The history itself (sessions, events, downloads, the chain check) is read
under `/api/v1/history/c-<bus id>/...`.

## REST API, stream protocol, metrics

- **REST:** `/api/v1/can/...` with a bearer token; the whole list with the bodies and
  answers is in `GET /api/v1/openapi.json` (no token needed), and an overview in the
  guide's [*REST API*](user-guide/rest-api.md). `GET /api/v1/info` lists the features `can`, `can-lend`,
  `can-record` and `live-settings`: a bus's answer has `live_change` (`null`, `changed`,
  `added`), a change's `"saved": false`; `GET .../buses/{id}/default` is what `config.json`
  has, `POST .../save-default` and `.../revert` (admin token; also for a bus deleted live)
  keep or drop its live change, `GET /api/v1/live-changes` lists every live change. Frames
  in JSON: `{"id": "123" | "18DAF110x", "data": "0102", "fd": false, "brs": false, "rtr":
  false, "len": n, ...}` (a 29-bit identifier ends in `x`); a received frame also has its
  `"dlc"` (a classic frame's 9 to 15 where it carried one), and a frame to send may have
  `"dlc": 9..15` with 8 data bytes on a bus that runs cc-len8-dlc. `PUT
  .../buses/{id}/settings` takes every field of the bus's `bus` section but `manage`
  (those left out stay as wanted, the modes for driver tests and TDC too) and answers with
  what the adapter runs, `ok: false` and the reason when it can't; what it sets is a live
  change of the bus. `POST .../buses/{id}/send` answers each frame's result once its echo
  came, waiting a second by default (`?wait=` 0 to 30 s), and the send goes on after the
  answer: its `batch` is for `GET .../send/{batch}`, which reports every frame's final result
  (sent, expired, failed with the reason, a refusal), and for `DELETE .../send/{batch}`, which
  drops its frames still queued (those already in the adapter can't be taken back). The wait
  runs on the event loop and holds no thread; a bus that stops ends the send, and a frame
  without a final result then — still queued, or already in the adapter (which may have gone
  out all the same) — is `failed` (`session-closed`).
- **Live stream:** a WebSocket at `/api/v1/can/buses/{id}/stream`, subprotocol
  `ser2netweb.can.v1`, with a bearer token or the web UI's sign-in: binary frame batches with
  both time stamps, events (results, losses, state, settings, locks), control requests
  (filters, periodic frames, locks, settings, flush, restart), resuming after a reconnect
  from a sequence number (one past the bus's last frame, from before the bus started anew,
  gets the frames the server keeps and `reset: true`). A client that gives `subscribe` a name
  for itself (`client`) ends its own connection before with it, which the server may still take
  for alive. The messages are defined in
  `ser2netweb/can/stream.py` (the client package has a byte-identical copy). At most 4
  streams per user and bus, 16 per bus, 64 in all.
- **Metrics** (`/metrics`, only while CAN buses exist): `ser2net_can_buses`,
  `ser2net_can_bus_state` and `ser2net_can_link_state` (one series per state),
  `ser2net_can_frames_rx_total`, `ser2net_can_frames_tx_total`,
  `ser2net_can_error_frames_total`, `ser2net_can_frames_dropped_total` (lost below
  ser2netweb: the socket buffer, the adapter), `ser2net_can_bus_load_percent`,
  `ser2net_can_tec`, `ser2net_can_rec`, `ser2net_can_sessions`; labels `bus` and `id`. The
  counters start again when a bus starts. `/api/v1/health`, the systemd status line and the
  LAN cluster's fleet view count the running buses.
- **Live pcapng over HTTP:** `GET /api/v1/can/buses/{id}/pcap` (any token; the page's
  session too) streams the bus's frames from then on as pcapng until the bus stops or the
  client goes, with the native stream's limits; `POST .../identify` (operators) blinks the
  adapter's LED.
- **Files:** `can/<bus id>/` (its databases; `replay/`: log files uploaded for a running
  replay), `logs/can/<bus id>.log`, `traces/can/` (its recordings) in the data directory; backups and an admin's mappings export carry the buses (`can_buses`). A 3.1
  release drops `can_buses` from `config.json` at its first save (the newest backup keeps
  them).

## Troubleshooting

### A lone target gets no acknowledgement

*Seen as:* the target sends the same frame over and over, error frames and no valid frame;
with sending, your frame stays **stuck** in the transmit path and the adapter's transmit
counter stops at 128 (error passive, never bus-off). *Diagnosis:* "Error frames but not one
valid frame" (the adapter listens only) or "Nobody acknowledges this adapter's frames".
*Fix:* a second node that takes part (the adapter itself with **Take part in the bus**), the
same bit rate, and a powered transceiver in normal mode. "Works only with the analyzer
attached" is the same thing seen from the target's side: the Diagnosis tab notes it
("This adapter acknowledges every frame"). **Flush** drops a frame that should not go out
any more.

### Termination and wiring

*Seen as:* bus errors between valid frames, error frames, error passive, a node that comes
and goes. CAN needs 120 Ω at each of the two ends: about 60 Ω between CAN-H and CAN-L with
the power off. The Leaf v3 has no terminator of its own. Check CAN-H to CAN-H, CAN-L to
CAN-L and a common ground.

### Wrong bit rate

*Seen as:* every frame ends in an error, the receive counter climbs to 128, a node that keeps
sending goes bus-off. *Diagnosis:* "The nodes most likely run different bit rates" (or, while
listening only, "Error frames but not one valid frame"). *Fix:* the **bit-rate scan** (Bit
timing tab) finds the rate the others use; the calculator works out the registers for the
target's real clock (an 8 MHz crystal taken for 16 MHz halves the bit rate). CAN FD: the
data rate, bit rate switch and ISO mode must match too; "CAN FD frames don't get through"
and "This adapter may destroy CAN FD frames" point at a classic node on an FD bus.

### Bus-off

*Seen as:* the header's *On the bus* says **bus-off**, a banner, the finding "The adapter is
bus-off" ("goes bus-off again and again" for a loop), the alert rule *bus_off*,
`ser2net_can_link_state{state="bus-off"}`. The adapter sends nothing until it restarts: by
itself after the restart time (100 ms by default; 0 means only by hand), or with **Restart
after bus-off** (Transmit tab, `POST .../busrestart`, `busrestart()` of the client
library). On Linux the restart needs the helper. Bus-off over and over
means a real fault (bit rate, wiring) that the restart only repeats.

### "No buffer space available"

A SocketCAN program gets this when the interface's transmit queue is full, nearly always
because nobody acknowledges and the first frame is retried forever. ser2netweb never fills
the adapter's queue (a window of 4 frames; a client sending alone at most the interface's
`txqueuelen`, and only on a bus that acknowledges): frames wait in each client's own queue, the
path is shown as **stuck**, a frame that waited longer than its maximum age is `expired`,
and a client whose queue is full gets `queue-full`. Fix the acknowledgement (above); on a
local vcan from `attach`, the bridge's refusals are counted and logged.

### Frames lost

**Lost** in the header and `ser2net_can_frames_dropped_total` count frames lost below
ser2netweb (the socket's receive buffer, the adapter's overrun); the Clients tab counts what
a client could not take, and clients get `lost` events. *Diagnosis:* "The adapter lost
frames", "Frames were lost between the adapter and ser2netweb" (start the helper: it raises
the receive buffer), "A client could not keep up".

### A Leaf v3 is not recognised

*Seen as:* the bus says the adapter is not there ("Plug the adapter in …"), `ip link` has no
`can0`, `lsusb` shows `0bfd:0117`. *Health report:* "Linux X does not know the Kvaser Leaf
v3" with the kernel's version, or "No driver for the …" when `kvaser_usb` is missing (Ubuntu:
`linux-modules-extra-$(uname -r)`). *Fix:* Linux 6.9 or later (Ubuntu 24.04: the HWE kernel),
or Kvaser's own drivers for the kernel you have.

### Kvaser's linuxcan is installed

*Health report:* "The kvaser_usb driver is blacklisted" (the modprobe file and line) and
"Kvaser's linuxcan drivers are loaded". linuxcan (CANlib for Linux) blacklists the kernel's
driver, so Kvaser adapters have no `can0`. Either remove the blacklist line and linuxcan and
re-plug the adapter (SocketCAN), or keep linuxcan and give the bus the backend `pythoncan`
with the interface `kvaser`.

### Windows: another program has the Kvaser channel

*Seen as:* "The adapter runs other settings than wanted" with what was wanted and what the
adapter runs; *Diagnosis:* "The adapter does not run the wanted settings" saying that another
program holds the channel's init access. CANlib gives the bit rate and the modes to the
program that opened the channel first and silently ignores the others. Close that program
(CanKing, another CANlib tool) or set the same bit rate there; within about 5 s of the other
program letting go, the bus sets the channel up with its own settings by itself. Or start
ser2netweb first. A settings change made meanwhile is refused with that reason. A bus that
should only listen on a channel that would acknowledge (and no other program has it) is
closed again instead of joining the bus.

### The settings did not take on Linux

*Seen as:* the same banner, with "needs the ser2netweb helper (or ser2netweb running with
CAP_NET_ADMIN)"; *health report:* "ser2netweb can't change CAN interfaces by itself". Start
the helper and allow the interface in `/etc/ser2netweb/helper.json`, or set the interface up
with systemd-networkd / `ip link` and untick **Set the adapter's bit timing and modes**. With
networkd, the bus's form must ask for what networkd sets.

### CAN sockets can't be opened

*Health report:* "CAN sockets can't be opened". Load `can_raw` (`sudo modprobe can_raw`),
and check that a unit you copied by hand lists `AF_CAN` in `RestrictAddressFamilies=`.

### WSL2

WSL2 sees a USB adapter of the Windows computer only once it is attached with usbipd-win,
and the WSL kernel may lack the CAN modules and drivers (`sudo modprobe vcan` and the health
report say). On a Windows developer PC the simplest is the client on Windows itself (the
Kvaser virtual channel, python-can); inside WSL2, `dump`, `send`, `pcap` and the python-can
interface need only the network, and `attach --vcan` needs `vcan` in the WSL kernel. None of
this has been tried on WSL2 yet.

## The Kvaser Leaf v3 in practice

What two Leaf v3 (firmware 3.38) showed on Ubuntu 24.04 with Linux 7.0 (`kvaser_usb`) and on
Windows 10 with Kvaser's drivers 5.53 (CANlib) and CanKing 7.6:

- **Error counters.** The Leaf reports its transmit and receive error counters as 0 / 0 even
  while it is error passive, through `kvaser_usb` and through CANlib alike (`ip -details`
  shows no `berr-counter` line). ser2netweb shows them as unknown ("TEC – · REC –"), not as 0,
  and the diagnosis does without them. The state (error active, passive, bus-off) is right.
- **Error frames.** Linux sends them with the bus error class and no protocol detail (no
  "no acknowledgement" flag): a frame nobody acknowledges shows as 16 bus errors, then error
  passive. With bus error reporting off there are no error frames at all, not even for the
  change to error passive; the state is in the status. There is no error-warning step: the
  counters it does not report go from active straight to passive. `kvaser_usb` reports the
  way into error passive but not the way out: ser2netweb takes the bus as error active
  again once 128 frames of its own were acknowledged and one was received since the last
  error frame, as the counters must have fallen by then (the driver's word stays in the
  status as `reported_state`).
- **Modes.** Classic CAN 10 kbit/s – 1 Mbit/s, CAN FD up to 1 Mbit/s / 8 Mbit/s, listen-only
  and `cc-len8-dlc`. `kvaser_usb` has no one-shot, triple-sampling, presume-ack or loopback
  mode (refused with that reason); python-can has no one-shot mode either. Through CANlib
  ser2netweb sets non-ISO CAN FD and cc-len8-dlc, and leaves TDC to the adapter (see
  [Windows](#windows-kvaser-canlib-through-python-can)); the Leaf v3 does not take triple
  sampling with the quanta of a bit rate (refused, with that reason), though CANlib's preset
  bit rates report three samples; loopback and presume-ack are refused there too, and a bus
  stored with loopback sends nothing. Linux reports no transmitter delay compensation values
  for it (so TDC is greyed out).
- **CAN FD timing.** The bit rate switches at the nominal sample point, so CAN FD nodes must
  sample the arbitration phase at the same point. CANlib's presets do not do what Linux does
  (500 kbit/s at 80 % against 87.5 %, 8 Mbit/s at 60 % against 70 %), and a Leaf on Windows
  and one on Linux lost 500k/2M, 500k/4M, 500k/8M and 1M/8M frames with them. With the
  sample points left to the adapter, ser2netweb therefore runs a Kvaser through CANlib at the
  timing Linux's `kvaser_usb` gives it (the same quanta), so both nodes agree; sample points
  that are given are used as they are on both.
- **Sending rate through CANlib.** Each frame waits in the window (`tx.window`, 4) until
  its echo comes back. On Windows a bus through CANlib sent about 450 frames/s, whatever the
  bit rate (about 900 with a window of 8); on Linux the same Leaf sent 3300 frames/s at
  1 Mbit/s. Both were measured before 3.12.0. Most of the Windows figure was ser2netweb's own
  wait: up to and including 3.12.0, its transmit thread on Windows noticed an echo up to 10 ms late while
  frames were waiting. It now goes on within about a millisecond, and a client sending alone
  has up to 8 ms of frames, at most 32, waiting for their echoes together (the burst,
  `tx.burst_ms`; with SocketCAN up to the interface's `txqueuelen`). What a Leaf reaches
  through CANlib now is not measured yet: for a load test near the bus's limit, generate
  the load from Linux. Rest-bus timing and a 100 frames/s soak were well inside the old
  rate already.
- **Bus-off on Windows.** The Leaf leaves bus-off by itself through CANlib. With a restart
  time of 0, ser2netweb takes its handles off the bus at the bus-off, so the bus stays
  bus-off until it is restarted by hand, as on Linux. This holds also when another program
  (CanKing) keeps the channel on bus and the channel reports error active again. With a
  restart time, the Leaf is often back before it. Every bus-off is in the log (one line per
  10 s in a loop, with the count).
- **Error frames and states on a bus.** `kvaser_usb` gives its error frames as "bus error"
  without detail (no bit, stuff, form or acknowledgement class), and CANlib as "protocol
  error", in bursts at a state change. While a Leaf only listens, a node with no other
  partner repeats its frame back to back, and every copy arrives as a valid frame (the
  sender, error passive, disturbs nobody with its error flags); the diagnosis names that.
  A bit rate scan finds such a sender too.
- **The transmit path.** The interface takes about 138 frames (its queue of 10 plus the
  adapter's) before "No buffer space available"; Flush takes the interface down and up, which
  drops what waits. The driver counts every start of the interface in its restart counter,
  so the status's "restarts" also counts set-ups and flushes; bus-offs are counted apart.
- **Time stamps.** Linux 7.0 stamps received and transmitted frames with the adapter's clock.
- **The LED.** "Blink its LED" works on Linux (`ethtool --identify`, from Linux 6.17) and on Windows, where it
  switches the LEDs on and off in turn (one long "on" shows nothing while the channel is on
  bus).
- **Plugged in later, numbered anew.** CANlib finds an adapter plugged in (or attached over
  USB/IP) after ser2netweb started, and then numbers its channels anew: a Leaf that comes in
  may take the number a virtual channel had. Buses keep their device (Kvaser adapters by serial
  number; virtual channels as `0:0`, `0:1`, their channel on the virtual device).
- **Its serial number** is `014244-27449` on Linux and in Device Manager (the end of the EAN,
  then the serial) and `27449` in CANlib; through CANlib ser2netweb
  takes either, on Linux (SocketCAN, and lending the adapter) the long one.
- **Lending.** usbip-win2 0.9.8.1 (signed, no reboot, no administrator for attaching) runs
  CanKing on a lent Leaf as on a local one; "Blink its LED" from Windows blinks the Leaf at the
  server. A short break in the network (tens of seconds) heals by itself within the lease's
  reattach time, a long one ends the lease; after that usbip-win2 keeps trying the old bus id
  until `usbip.exe attach … --stop`.

## What has not been checked on hardware yet

Checked on hardware (see above): with one Leaf v3 per computer and no bus, the Linux and
Windows backends, the diagnosis of a lone adapter, settings, CAN FD set-up, the LED,
re-plugging, CanKing on the same channel and the developer clients over the network. Then two
Leaf v3 on one bus, one on Linux (`kvaser_usb`) and one on Windows (CANlib), first on a short
unterminated cable at 250 kbit/s (traffic both ways and its order, the adapter's time stamps,
latency, bit rate mismatches with bus-off loops, restarts by itself and by hand, listen only
and Flush, the bit rate scan, the rest-bus simulation's cycle times within 1 %, a 60 % load,
recordings and replay, the CanKing bridge, the developer clients, lending to Windows while the
other node sends), then terminated at both ends with 120 Ω: every classic bit rate from 10
kbit/s to 1 Mbit/s with sample points from 70 to 87.5 %, jump widths 1 and 2 and
register-style segments, two nodes sampling at different points; CAN FD 250k/1M, 250k/2M,
500k/1M to 500k/8M and 1M/2M to 1M/8M, every length to 64 bytes, with and without the bit rate
switch, data sample points given and left open; non-ISO CAN FD on both and an ISO node against
a non-ISO one (failing, as it must); classic DLC 9 to 15 both ways; TDC auto at 1M/8M; the
modes each adapter lacks refused with the reason (loopback, presume-ack, triple sampling, TDC
on Linux, manual TDC through CANlib); both directions at once at 125k, 500k, 1M, 500k/2M and
1M/8M without a frame lost or out of order; latency on the adapter's clock (0.4 ms at 1
Mbit/s, 0.5 ms at 1M/8M, 1.3 ms at 125k); and an overnight run at 100 frames/s each way (8.7
hours on the final code) without a loss.

Still to be checked: a full load at 1 Mbit/s (about 8000 frames per second; the bench reached
3300 from Linux, and about 450 through CANlib on Windows, both before 3.12.0's burst for a
lone sender), a Leaf v3 taking three samples per
bit (it refused at 125 kbit/s), a jump width of 4 at a high sample point through CANlib
(refused: CANlib's classic parameters allow no such timing), and in exclusive mode the vendor
tools that open only physical channels, J2534 and RP1210. Exclusive mode stays experimental.
