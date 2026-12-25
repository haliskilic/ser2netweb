---
title: "CAN bus over Ethernet with a USB-CAN adapter"
description: "Share a USB-CAN adapter on Linux (SocketCAN) or Windows (Kvaser CANlib) over the network with ser2netweb: a bus page, a client, python-can, socketcand."
---

**🌐 [Türkçe](../tr/use-cases/can-over-ethernet.md) · [English](can-over-ethernet.md)**

# CAN bus over Ethernet

Goal: a USB-CAN adapter plugged into one computer becomes a CAN bus that people on other
PCs use over the network — in the browser, with the `ser2netweb-can` client, from python-can
or through standard network services.

## Prerequisites

- ser2netweb installed on the computer with the adapter, its web UI open, and an admin
  account (only admins create buses).
- **Linux:** a SocketCAN adapter that `ip -details link show` lists as `can0`, `can1`, … .
  A Kvaser Leaf v3 needs the kernel's `kvaser_usb` from Linux 6.9 on (Ubuntu 24.04: the HWE
  kernel). Changing the bit rate needs root rights: the optional root helper or
  systemd-networkd ([The bit rate on Linux](../CAN.md#the-bit-rate-on-linux)); without
  them ser2netweb uses the adapter as it is set up.
- **Windows:** Kvaser Drivers for Windows (CANlib). python-can is inside the Windows
  executable (winget, Scoop, Chocolatey too); a pip install needs `ser2netweb[can]`.
- On the developer PC: Python 3.9 or later for the client.

## Steps

1. **Add the bus:** **CAN → Add CAN bus**. Pick the adapter under *Adapters on this
   computer* (the USB serial number finds the same adapter whatever its interface is
   called), the bit rate, **Classic CAN** or **CAN FD**.
2. **Listen or take part — choose one:** **Listen only** (never acknowledges, never sends; safe on
   any bus) or **Take part in the bus** (acknowledges every frame; may send when
   transmission is on). On a bench with one target, only *Take part* lets the target's
   frames be acknowledged.
3. **Transmission** (off by default): **Frames may be sent**, the identifiers that may be
   sent (`100-1FF, 7DF, 18DA0000x-18DAFFFFx`; blank: all) and a rate limit per client.
4. **Create and save as default** (a bus's changes are live until saved as default).
5. **Make a token** for the PC: **Settings → Access tokens** (shown once). It acts as you,
   with at most your role: a *viewer* token watches, sending needs *operator*.
6. **On the developer PC** (`lab-can` is the bus's name; the URL is the web UI's, as the
   browser shows it):
   ```bash
   pip install "ser2netweb-can[python-can]"
   export SER2NETWEB_URL=https://lab-pc:8080 SER2NETWEB_TOKEN=s2n_...
   ser2netweb-can buses                                  # the server's buses
   ser2netweb-can dump lab-can --filter 7E8:7F8          # candump -L lines; --format json
   ser2netweb-can send lab-can 123#DEADBEEF 18DAF110#0201050000000000
   ```
   From python-can:
   ```python
   import can
   bus = can.Bus(interface="ser2netweb", channel="lab-can")   # url, token: the variables above
   ```
   For can-utils and other SocketCAN programs on Linux, mirror the bus onto a local vcan:
   ```bash
   sudo modprobe vcan
   sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up    # mtu 72: CAN FD
   ser2netweb-can attach lab-can --vcan vcan0
   candump -e vcan0            # the bus, error frames included
   ```
7. Optional, for existing tools: the bus's **network services**, each off until switched on —
   socketcand (TCP 29536), SLCAN (TCP 3333), cannelloni (UDP and/or TCP 20000) and pcapng.

## Check that it works

- The bus's page shows the live trace, the error state and counters, the bus load and the
  frames per second; the **Diagnosis** tab (under **Setup**) says in plain words what it
  sees (for example a lone target that nobody acknowledges).
- `ser2netweb-can status lab-can` answers from the PC.
- A frame that can't be sent is refused with its reason: `listen-only`, `tx-disabled`,
  `id-not-allowed`, `locked`, `rate-limit`, … .

## Limits

- **Shared mode is not a local adapter:** vendor tools that open only physical channels,
  J2534 and RP1210 don't work through it; a tool's own timers get the network's jitter
  (periodic frames from the server don't). Lending the adapter itself over USB/IP
  (exclusive mode) is experimental and needs a Linux server.
- **The network services have no password:** they listen on 127.0.0.1 by default; keep
  them there (an SSH tunnel) or name the client addresses. A token over plain `http://`
  travels readable: use HTTPS on a network you don't trust.
- python-can's `socketcand` interface is classic CAN only.
- Not checked on hardware yet: a full load at 1 Mbit/s (the bench reached about 3300 frames
  per second from Linux and about 450 through CANlib on Windows, both before 3.12.0's burst
  for a client that sends alone: [Sending rate through
  CANlib](../CAN.md#the-kvaser-leaf-v3-in-practice)).
- A Windows host needs a firewall rule for the network services.

## Reference

- [CAN buses (guide)](../user-guide/can.md) · [CAN buses (full guide)](../CAN.md):
  [Requirements](../CAN.md#requirements), [Setting up a bus](../CAN.md#setting-up-a-bus),
  [Shared and exclusive mode](../CAN.md#from-developer-pcs-shared-and-exclusive-mode),
  [Access tokens](../CAN.md#access-tokens), [Client recipes](../CAN.md#client-recipes),
  [Network services](../CAN.md#network-services), [Troubleshooting](../CAN.md#troubleshooting)
- [Live and default settings](../user-guide/live-settings.md) ·
  [Traffic history](../user-guide/traffic-history.md) · [Windows](../WINDOWS.md#can-buses)
