# ser2netweb-can

The developer-PC side of the CAN buses a [ser2netweb](https://github.com/haliskilic/ser2netweb)
server shares: a USB-CAN adapter on a lab computer, used from your own computer as if it
were plugged in there.

- **`ser2netweb-can`**, a command: list the buses, watch one (candump's format or JSON),
  send frames (cansend's syntax), capture for Wireshark (pcapng), change the bit rate,
  lock a bus while you flash, attach a bus to a local interface.
- **A python-can interface**, `interface="ser2netweb"`: every tool that takes its bus from
  python-can works with the remote bus (Zephyr's `west flash --runner canopen`, canopen,
  cantools, udsoncan, your own test scripts).
- **Bridges** to a local CAN interface, both ways: a SocketCAN `vcan` on Linux (can-utils,
  Wireshark, the kernel's ISO-TP and J1939, every SocketCAN program) and a Kvaser virtual
  channel (Kvaser CanKing and the CANlib tools).
- **A client library**, `CanClient` (asyncio) and `SyncCanClient` (threads), for your own
  tools.

**Licence: MIT** (see
[LICENSE](https://github.com/haliskilic/ser2netweb/blob/main/clients/ser2netweb-can/LICENSE)).
The server, ser2netweb, is AGPL-3.0 or commercial; this client is a separate package under
the MIT licence so that it can be imported by any test software, open or closed, without
the server's licence reaching into it. It contains no code of the server.

It needs Python 3.9 or later and one package, `websockets`. The python-can interface and
the Kvaser bridge need `python-can` too (the extra `python-can`).

## Install

From PyPI:

```sh
pip install "ser2netweb-can[python-can]"
```

from a checkout of the ser2netweb repository:

```sh
pip install "./clients/ser2netweb-can[python-can]"
```

or straight from GitHub (what its `main` branch has):

```sh
pip install "ser2netweb-can[python-can] @ git+https://github.com/haliskilic/ser2netweb#subdirectory=clients/ser2netweb-can"
```

Leave out `[python-can]` when you only need the command and the library.

## The server and the token

The client talks to a ser2netweb server (3.2 or later) that has a CAN bus set up: its
REST API under `/api/v1/can` and its live stream (a WebSocket, protocol
`ser2netweb.can.v1`). It signs in with a token of the server, sent as
`Authorization: Bearer <token>`:

- best, your own **access token** (*Settings → Access tokens* on the server, shown once): it
  acts as your account, with your role as it is now and at most the role you give it, and
  the server's locks and audit log name you (the same holder as your browser);
- or a token an admin issued (*Settings → REST API token*, *More tokens*), which acts as
  `api-token:NAME`.

A *viewer* token watches; an *operator* token may also send, lock the bus, flush it and
restart it after bus-off, and change its settings where the bus allows operators to (else
that needs an admin). Sending also needs transmission switched on for the bus and the
server's adapter taking part in the bus (not listening only).

Each setting is taken from the first place that has it:

1. the options `--url`, `--token`, `--ca-file`, `--fingerprint`
   (python-can: `url=`, `token=`, `ca_file=`, `fingerprint=`);
2. the environment: `SER2NETWEB_URL`, `SER2NETWEB_TOKEN`, `SER2NETWEB_CA_FILE`,
   `SER2NETWEB_FINGERPRINT`;
3. the config file, `~/.config/ser2netweb-can.ini` (`$XDG_CONFIG_HOME` when set; Windows:
   `%APPDATA%\ser2netweb-can.ini`; another one with `--config FILE`):

```ini
[default]
url = https://lab-pc:8080
token = s2n_...
# the bus when a command names none
bus = lab-can
# a self-signed certificate: its SHA-256 fingerprint
# fingerprint = sha256:3A:7F:...
# or the CA that signed it
# ca_file = /etc/ssl/lab-ca.pem

[rig2]
url = https://rig2:8080
token = s2n_...
```

`--profile rig2` (python-can: `profile="rig2"`) picks another section; its values then come
before the environment's. Keep the file private (`chmod 600`): the command warns when
others may read a file with a token in it.

The URL is the one the browser shows for the admin UI, with the path prefix when the server
sits behind a reverse proxy (`https://lab.example.com/ser2netweb`).

### TLS

With `https://` the server's certificate is checked against the system's trust store.
A lab computer usually has a self-signed certificate; give either the CA file
(`--ca-file`) or the certificate's **SHA-256 fingerprint** (`--fingerprint`), which is
checked right after the TLS handshake, before the token is sent:

```sh
openssl s_client -connect lab-pc:8080 </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256
```

With `http://` the token travels unencrypted; the command warns when the server is not on
this computer.

## Commands

`BUS` is the bus's name or id; without one, `bus = ...` of the config file is used.

### buses, status

```console
$ ser2netweb-can buses
ID            NAME     STATE    LINK          BIT RATE     MODE    RX/S  LOAD  CLIENTS
b0c4a9e1f2d3  lab-can  running  error-active  500k/2M FD   active  812   4.7%  3

$ ser2netweb-can status lab-can
lab-can (b0c4a9e1f2d3): running
  adapter   can0 (Kvaser Leaf v3 (kvaser_usb), serial 12345, usb 1-2)  caps: fd, listen-only, one-shot
  link      error-active  TEC 0  REC 0  restarts 0  bus errors 0
  settings  500000 bit/s, CAN FD 2000000 bit/s, takes part in the bus
  ...
```

`--json` prints the server's answer as it is.

### dump

```sh
ser2netweb-can dump lab-can                              # everything
ser2netweb-can dump lab-can --filter 7E8:7F8 --filter 18DAF100:1FFFFF00
ser2netweb-can dump lab-can --format json --count 100
ser2netweb-can dump lab-can --after 0 > trace.log        # what the server still keeps, then live
```

The default output is candump's log format (`candump -L`), which `canplayer`, python-can's
log reader and `cantools decode` read:

```
(1764420001.123456) lab-can 123#DEADBEEF R
(1764420001.124001) lab-can 18DAF110##1000102030405060708090A0B R
(1764420001.125310) lab-can 7DF#0201050000000000 T
```

`R` marks a frame received from the bus, `T` one the server's adapter sent (for a client
of the server). A classic frame of 8 bytes that carried a DLC of 9 to 15 shows it as
can-utils does, `123#1122334455667788_C`, a remote request too, `123#R8_C` (`"dlc"` in
`--format json`). Time stamps are the server's, taken when the frame came in from the
adapter (the kernel's or CANlib's receive time; the adapter's own clock is in `hw` of
`--format json`); `--clock local` moves them onto this computer's clock (by the measured
offset between the two). Filters are candump's `ID:MASK` (hex; an identifier of 8 digits,
or with a trailing `x`, is a 29-bit one) and are applied by the server, so only matching
frames travel. The interface name in the lines is the bus's name, cut to the 15 characters
canplayer takes (`--interface NAME`: another one). Error frames are shown unless `--no-errors`. Frames lost on the way (a slow
network, a slow reader) and frames the server no longer had (after a reconnect, or of
`--after`: one request replays at most 50 000) are never left out silently: a `# lost N
frame(s)` or `# the server no longer had N frame(s) after #SEQ` line goes to standard
error (with `--format json`: an `{"event": "lost", ...}` or `{"event": "gap", ...}`
line). Behind a filter the number is "up to N": the server counts every frame of the bus.
When the bus started anew in between (restarted, or its adapter or stored settings
changed), its frames are numbered from 1 again: the line says so, and the dump goes on
with everything the new run still has. A dump the server ends for good (the token revoked,
the bus deleted) ends with exit status 3 (see below), never 0.

### send

```sh
ser2netweb-can send lab-can 123#DEADBEEF
ser2netweb-can send lab-can 18DAF110#0201050000000000 7DF#R8 123##1112233445566778899AABB
ser2netweb-can send lab-can 100#01 --repeat 10 --gap 5      # 10 times, 5 ms apart on the bus
ser2netweb-can send lab-can 123#1122334455667788_C          # 8 bytes with the DLC 12
```

cansend's syntax: `123#…` an 11-bit identifier (3 hex digits), `12345678#…` a 29-bit one,
`123#R` / `123#R4` a remote request (with its DLC), `123##F…` CAN FD where the digit `F`
after `##` is the flags nibble (1: bit rate switch), `123#1122334455667788_C` a classic
frame of 8 bytes that carries the DLC after `_` (9 to F; only on a bus that runs
cc-len8-dlc, see `set`). Each frame's result is printed: `sent (#seq)`, or why not
(`tx-disabled`, `locked`, `not-allowed`, `fd-on-classic-bus`, `raw-dlc-off`, `queue-full`,
`expired`, ...). The exit status is 1 when a frame was not sent. With
`--gap`, each frame may wait as long as the gaps before it take, on top of the bus's own
limit (`max_age_ms`). A long series (`--repeat 5000`) is handed over in parts, as the server
keeps only so many frames of a client waiting. The command ends early when no frame went
out for `--timeout` (5 s) longer than those handed over take: they are dropped then, unless
the adapter already has them, and the rest is `not-tried`.

### pcap (Wireshark)

```sh
ser2netweb-can pcap lab-can | wireshark -k -i -
ser2netweb-can pcap lab-can --filter 700:700 -o flash.pcapng
```

On Windows, run the pipe in `cmd.exe` (Windows PowerShell 5.1 changes binary data that goes
through a pipe: in a PowerShell window, type `cmd` first), and give Wireshark's full path,
which is usually not on `PATH`:

```bat
ser2netweb-can pcap lab-can | "C:\Program Files\Wireshark\Wireshark.exe" -k -i -
```

pcapng with link type `LINKTYPE_CAN_SOCKETCAN` (227) and nanosecond time stamps: Wireshark
decodes CAN, CAN FD and error frames and its CANopen, J1939, ISO-TP/UDS, XCP dissectors
apply. The packet direction tells received frames from sent ones; frames lost on the way
are recorded (the drop count of the next packet, and the totals at the end).

### set

```sh
ser2netweb-can set lab-can --bitrate 250000
ser2netweb-can set lab-can --fd --data-bitrate 2000000
ser2netweb-can set lab-can --listen-only        # never acknowledges, never sends
ser2netweb-can set lab-can --normal             # takes part in the bus
```

Also `--sample-point`, `--data-sample-point`, `--one-shot` / `--no-one-shot`,
`--restart-ms`. What is not named stays as the bus has it, except that a new bit rate or
sample point drops the time segments set for the old one. Changing a shared bus needs the
right to (an admin, or an operator where the bus allows it) and nobody else holding its
settings lock. The answer shows what the adapter really runs.

The modes for testing a CAN driver, each with its way back:

```sh
ser2netweb-can set lab-can --cc-len8-dlc            # classic DLC 9 to 15 (--no-cc-len8-dlc)
ser2netweb-can set lab-can --fd-non-iso             # CAN FD before ISO 11898-1:2015 (--iso)
ser2netweb-can set lab-can --loopback               # (--no-loopback)
ser2netweb-can set lab-can --presume-ack            # (--no-presume-ack)
ser2netweb-can set lab-can --triple-sampling        # classic CAN (--no-triple-sampling)
ser2netweb-can set lab-can --tdc-mode auto --tdco 15
ser2netweb-can set lab-can --tdc-mode manual --tdcv 8 --tdco 15 [--tdcf 4]
ser2netweb-can set lab-can --tdc-mode off           # or default: the driver's choice
```

Transmitter delay compensation (`--tdc-mode`, `--tdcv`, `--tdco`, `--tdcf`: CAN clock
periods, 0 to 127) and non-ISO CAN FD are CAN FD settings; `--no-fd` takes them back to
not asked for. An adapter that lacks a mode refuses it with the reason (the command then
ends with 1): on Linux the modes its driver has; a Kvaser through CANlib (Windows) has
cc-len8-dlc, non-ISO CAN FD, triple sampling and TDC auto (the adapter's own: CANlib
takes no TDC values), not loopback, presume-ack, manual TDC or TDC off; other adapters
through python-can have none of them, TDC off included.

### lock, unlock

```sh
ser2netweb-can lock lab-can --minutes 30 --note "flashing the ECU"
ser2netweb-can unlock lab-can
```

While you hold it, only your user's sessions may send (`--kind tx`) and change the bus's
settings (`--kind config`); `all`, the default, is both. Your user is your account with
your own access token (your browser shares the lock), `api-token:NAME` with a token an
admin issued. Everybody sees who holds it, until when, and why. A lock ends by itself at
its time. `unlock` gives back your own lock only: while somebody else's stays, it names the
holder and ends with 1.

### attach (a local CAN interface)

**Linux, vcan:**

```sh
sudo modprobe vcan
sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up   # mtu 72: CAN FD
ser2netweb-can attach lab-can --vcan vcan0
```

Now `candump vcan0`, `cansend vcan0 123#01`, Wireshark on `vcan0`, `isotpsend`, J1939
sockets, `python-can` with `interface="socketcan"` and every other SocketCAN program work
with the remote bus. Frames written to vcan0 are sent through your session (your user's
rights and locks apply; refusals are counted and logged), frames of the bus are written to
vcan0, error frames included (`candump -e vcan0`); a classic frame's DLC of 9 to 15 goes
both ways (`cansend vcan0 123#1122334455667788_C`, for a bus that runs cc-len8-dlc). Nothing is sent twice: the bridge never
reads back what it wrote, and the server does not send your own frames back. When a program
writes frames with small gaps (ISO-TP separation time, a flasher), the gaps go along, so the
server keeps them even when the network delivered the frames in one burst. A program that
never pauses (a frame every 10 ms, all day) is sent about 0.3 s late that way, so that a
transfer in between keeps its spacing; `--no-pacing` leaves the gaps out and sends every
frame at once. The bit rate set on vcan0 means nothing: the bus's settings are changed
with `ser2netweb-can set`. `--stats 10` prints the counters every 10 seconds; Ctrl+C ends
the bridge. Frames written to vcan0 faster than they can be read here are counted and
warned about.

When the connection breaks, the bridge connects again by itself. The frames the bus carried
meanwhile are then not written to vcan0 any more once they are older than a second: programs
there would take them for new ones, and might answer them onto the bus. They are counted as
lost. `--replay` writes them all the same, those the server still has. In the other
direction, frames the network holds back longer than their maximum age (and a second) are
dropped instead of being sent onto the bus late.

One bus is attached to an interface once: a second `attach` of the same bus to it is
refused, as the two would send each other's frames onto the bus without end. For the same
reason the bridge ends when the interface turns out to be the server's own adapter (both on
one computer). Two different buses on one vcan are fine: that joins them.

**Kvaser virtual channel (Windows; Linux with Kvaser's linuxcan), for CanKing:**

1. Install the Kvaser driver with its **virtual channels** (an option of the driver's
   set-up) and `pip install "ser2netweb-can[python-can]"`.
2. Find the channel numbers of the virtual device:
   `python -c "import can; print(can.detect_available_configs('kvaser'))"`
   (for example 0 and 1: "Kvaser Virtual CAN Driver", channels 1 and 2).
3. Attach the bus to one of them:
   `ser2netweb-can attach lab-can --kvaser-virtual 0`
4. In **Kvaser CanKing**, open the **other** channel of the same virtual device (1), with
   the bit rate (and CAN FD data rate) the bus runs, and go on bus. CanKing now shows the
   remote bus, and what it sends goes to it.

The bridge refuses a channel that is not virtual (it would put the remote bus onto a real
one). The bit rate chosen in CanKing only sets the virtual channel; the bus's own settings
are changed with `ser2netweb-can set` (the bridge opens its channel again with the new
values). CANlib error frames carry no detail, so CanKing shows the bus's error frames as
plain error frames.

### Exit status

0 done; 1 not done (a frame not sent, a request refused, the bridge stopped); 2 wrong
arguments or settings; 3 the server could not be used (address, token, certificate, no
such bus; also when it ends a `dump` or `pcap` for good: the token revoked, the bus
deleted); 130 interrupted with Ctrl+C (`attach` ends with 0 then).

## python-can

```python
import can

bus = can.Bus(interface="ser2netweb", channel="lab-can",
              url="https://lab-pc:8080", token="s2n_...")
bus.send(can.Message(arbitration_id=0x7DF, data=[2, 1, 0x0C], is_extended_id=False))
print(bus.recv(1.0))
bus.shutdown()
```

or through python-can's configuration (`~/can.conf`, `~/.canrc`; Windows: `can.ini`,
`%APPDATA%\can.ini`), as a context:

```ini
[lab]
interface = ser2netweb
channel = lab-can
url = https://lab-pc:8080
token = s2n_...
receive_own_messages = False
```

```python
bus = can.Bus(config_context="lab")
```

Without `url` and `token` they come from `SER2NETWEB_URL` / `SER2NETWEB_TOKEN` or the
`ser2netweb-can.ini` file (`profile=` picks its section). `can.detect_available_configs(
"ser2netweb")` lists the buses of that server.

How python-can's model maps onto a bus that others share:

- `can_filters` are applied by the server; only matching frames travel. With more than 64
  of them (what the server takes) every frame travels and the bus object picks them.
- `receive_own_messages=True` returns the echoes of this bus object's frames
  (`is_rx=False`); frames of other clients of the server come as received frames.
  `receive_error_frames=False` leaves error frames out.
- `send()` does not wait for the frame to be on the bus; a refusal (the bus is locked by
  somebody else, sending is off, ...) is logged and raised as `CanOperationError` at the
  next `send()`. `tx_confirm=True` (or `send(msg, timeout=...)`) waits for each frame's
  result and raises at once.
- `preserve_gaps=True` (the default) sends the time between two `send()` calls, below
  100 ms, along with the frame, as `attach` does: the server keeps the spacing of a burst
  however the network delivers it. A program that sends all the time without a longer pause
  is about 0.3 s late that way; `preserve_gaps=False` sends every frame at once.
- `send_periodic()` becomes a periodic job of the server, sent next to the adapter on the
  server's own timer (absolute deadlines, no drift) whatever the network does; with a
  `modifier_callback` (or several messages) python-can's own thread sends instead. The
  task's `modify_data()` gives the job new data from its next beat on (its timing and, for
  a `duration`, its count go on); `stop()` and `bus.stop_all_periodic_tasks()` end it.
- `state` is read from the bus and cannot be set (the bus is shared): `PASSIVE` when the
  adapter only listens, `ERROR` when it is bus-off, stopped or missing, else `ACTIVE`.
  It never means the controller is *error passive*: `bus.link_state` has its real state
  (`error-active`, `error-warning`, `error-passive`, `bus-off`), `bus.snapshot` the whole
  status (error counters, load, clients, locks).
- A classic `Message` of 8 data bytes with a `dlc` of 9 to 15 is a frame that carries that
  DLC, both ways: received so, and sent so where the bus runs cc-len8-dlc (else refused,
  `raw-dlc-off`). `bus.protocol` is `CAN_FD_NON_ISO` on a bus that runs non-ISO CAN FD.
- `bitrate`, `fd`, `data_bitrate`, `timing` (`can.BitTiming` / `can.BitTimingFd`),
  `listen_only` (or `state=can.BusState.PASSIVE`) change the bus only when given and
  different from what it runs, and only when your user may; otherwise opening the bus fails
  with the reason, also when the adapter ends up on another bit rate than asked.
  `apply_settings=False` never changes the bus (a difference is logged).
- `msg.timestamp` is in epoch seconds on this computer's clock: the server's stamp (taken
  when the frame came in from the adapter) moved by the measured clock offset.
- `flush_tx_buffer()` drops what waits in the server's adapter (operator).

### Zephyr: `west flash --runner canopen`

Zephyr's CANopen runner flashes a board over CAN through python-can and takes the bus from
a python-can configuration context:

```ini
# ~/can.conf
[lab]
interface = ser2netweb
channel = lab-can
url = https://lab-pc:8080
token = s2n_...
```

```sh
west flash --runner canopen --node-id 10 --can-context lab
```

The program download is many SDO round trips: over a slow network, raise the runner's SDO
timeout (`--sdo-timeout`). Locking the bus first (`ser2netweb-can lock lab-can --minutes 15
--note "west flash"`) keeps other clients from sending in between. The same context works
for Zephyr's CAN driver tests on real hardware (`west twister ... -X can:lab`).

## The library

```python
import asyncio
from ser2netweb_can import CanClient, outgoing

async def main():
    async with CanClient("https://lab-pc:8080", "lab-can", "s2n_...",
                         filters=[(0x7E8, 0x7F8)]) as bus:
        results = await bus.send([outgoing(0x7DF, b"\x02\x01\x0C")])
        print(results[0].result)                       # "sent", or why not
        async for item in bus.stream():                # frames and events
            print(item)

asyncio.run(main())
```

`SyncCanClient` is the same for code without asyncio (every method may be called from any
thread): `recv(timeout)`, `send(frames)`, `submit(frames, callback)`,
`subscribe(filters=..., errors=..., own=...)`, `periodic_add(frame, period, count)`,
`periodic_update(job, frame)`, `periodic_remove(job)`,
`lock(minutes, note)`, `unlock()`, `settings(bitrate=..., ...)`, `flush()`,
`busrestart()`, `sync_clock()`, `status()`; `snapshot`, `clock`, `stats`. A client takes at
most 64 filters. `settings()` takes the bus's
bit timing and modes, also those for driver tests (`fd_non_iso`, `cc_len8_dlc`,
`loopback`, `presume_ack`, `triple_sampling`, `tdc_mode` with `tdcv`, `tdco`, `tdcf`);
`fd=False` takes non-ISO and TDC back to not asked for. `outgoing(0x123, data, dlc=12)`
makes a classic frame of 8 bytes that carries a DLC of 12.

Frames (`Frame`) carry the server's sequence number, its time stamp (ns since the epoch,
server clock), the adapter's own time stamp when it has one, the identifier with the
`linux/can.h` flag bits, the flags (CAN FD, bit rate switch, ESI, sent by the server's
adapter) and, for the echo of a transmission, the session that sent it. Events (`Event`)
say what else happened: `lost` (frames dropped by the server or by this client because
nobody read them), `gap` (frames the server no longer had: after a reconnect, or after
`after_seq`; `reset` when the bus started anew; `filtered` when the number also counts
frames your filter leaves out), `disconnected` / `reconnected`, `periodic` (see below),
`state`, `settings`, `lock`, `closed`.

The client connects again by itself after a broken connection and asks for the frames
after the last one it got; periodic jobs are added again. One the server does not take at
that moment (the bus is still starting, somebody holds the lock, sending is off) waits and is
tried again: `periodic` events say `waiting`, then `running`, or `dropped` for one it will
not take (an identifier that may not be sent). When the bus started anew in
between (a restart; its status' `since` changed), its frames are numbered from 1 again:
the client takes everything the new run still has, after a `gap` event with `reset`. When
the server ends the stream for good (the token revoked, the bus deleted; not a reverse
proxy's own 404 while the server is away), `closed_error`
says why (`AuthError`, `NotFound`, ...). It measures the server's clock (the median of
several round trips) when it connects and every minute.

## Limits

- Error frames cannot be sent (the adapters do not generate them); they are received and
  shown.
- The vcan bridge needs Linux, root for creating vcan0 once, and `mtu 72` for CAN FD.
- The Kvaser bridge has been tested with Kvaser CanKing 7.6 on the virtual channels of
  Kvaser's Windows drivers 5.53, and in the tests with python-can's virtual interface
  standing in for CANlib; the assumptions about CANlib it relies on are listed at the top of
  `ser2netweb_can/bridge_kvaser.py`.
