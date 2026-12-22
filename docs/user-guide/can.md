---
title: "CAN buses overview: USB-CAN adapters on the network"
description: "A USB-CAN adapter (SocketCAN on Linux, Kvaser CANlib on Windows) shared over the network as a CAN bus: live trace, sending, bit timing, DBC signals, recordings."
---

**🌐 [Türkçe](../tr/kilavuz/can.md) · [English](can.md)**

# CAN buses: overview

This page is the overview of CAN buses: a USB-CAN adapter on the computer that runs ser2netweb, shared over the network. Setting up a bus, the developer-PC client, the network protocols and the bench results are in [CAN buses in depth](../CAN.md).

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
cross triggers, its traffic history and its log (the **Log** tab, 3.8.0), in tabs grouped
as **Live**, **Record**, **Sending** and **Setup** (3.10.0). Nothing runs until an admin
adds a bus; sending and the network services are off until switched on. The
form asks plainly whether the adapter **only listens** (it never acknowledges a frame) or
**takes part in the bus**: on a bench with one target, that decides whether the target's
frames are acknowledged at all. Like a mapping's, the form starts with the essentials (name,
adapter, bit timing, *Listen or take part*) and folds the rest into sections — **Transmission**,
**Network services**, **Lending**, **Signals**, **Alerts**, **MQTT**, **Recording** — each
with a badge such as *2 changed*: how many of its settings differ from a new bus's (3.11.0).
A bus's changes (its form, start and stop, the adapter
settings set on its page) are live like a mapping's until saved as default
([Live and default settings](live-settings.md)).

Like every mapping, every bus keeps a **traffic history** (100 MB by default): every frame
it carried, every frame a session sent with its result (sent, refused, expired, failed), who
used the bus (sessions with their user, address, frames in and out) and what happened to it
(bus state and bus-off, bit timing set, locks, leases, replays and other jobs, live changes,
start and stop, each with who did it); frames it could not keep are counted as gaps, never
dropped silently. A time range or one session of it can be **replayed to the bus**, as an
operator, through the same replay, transmit policy and locks as a recording
(*Replay from the history…* on the Replay tab): [`docs/CAN.md`](../CAN.md#traffic-history).

**The list** (**CAN** in the top bar) shows each bus as a row like a mapping's on the
dashboard (3.11.0): **Start** or **Stop** (operators) and **Open** on the row, and **More**,
a menu with **Restart** (operators), **Edit**, **Save as default** and **Back to default** (a
bus with a live change) and, apart, **Delete** (admins). A viewer has **Open** only. From the
keyboard, Enter, Space or ↓ opens the menu, ↑ ↓ Home End move in it and Escape closes it.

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
[`clients/ser2netweb-can`](../../clients/ser2netweb-can/README.md) (Python 3.9+, needs only
`websockets`; from PyPI: `pip install "ser2netweb-can[python-can]"`, from a checkout:
`pip install "./clients/ser2netweb-can[python-can]"`), so
that any test software may import it. A Leaf v3 needs Linux 6.9 or later; changing a
SocketCAN interface's bit rate needs the optional root helper `ser2netweb-helper.service`
(or systemd-networkd). The requirements, the set-up, the two modes with what each can and
can't do, the client recipes, lending step by step and troubleshooting:
**[`docs/CAN.md`](../CAN.md)**. Two Kvaser Leaf v3, one on Linux and one on Windows, were
checked on one bus: classic CAN from 10 kbit/s to 1 Mbit/s and CAN FD up to
1 Mbit/s / 8 Mbit/s ([what they showed](../CAN.md#the-kvaser-leaf-v3-in-practice)).

---

**Next:** [Traffic history](traffic-history.md) · **Related:** [CAN buses (full guide)](../CAN.md) · [Use case: CAN bus over Ethernet](../use-cases/can-over-ethernet.md)
