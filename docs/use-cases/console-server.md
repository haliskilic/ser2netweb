---
title: "Console server for network gear and boards"
description: "Reach the serial consoles of switches, routers and boards over the network with ser2netweb: a telnet port per console, a browser console, BREAK, history."
---

**🌐 [Türkçe](../tr/use-cases/console-server.md) · [English](console-server.md)**

# Console server for network gear and boards

Goal: the serial console ports of switches, routers and embedded boards, wired to USB-serial
adapters on one computer, are reachable over the network — from a telnet client per port and
from the browser — with a record of who used them.

## Prerequisites

- ser2netweb installed on the computer with the adapters, its web UI open (see
  [Share a USB serial device](share-serial-port.md), steps 1–2).
- One adapter (or one channel of a multi-port adapter) per console, with the right console
  cable, and each console's serial settings.
- Linux: stable device names. A `/dev/serial/by-id/…` name follows the adapter's serial
  number; identical adapters without one, and the channels of a multi-port chip (FT4232H),
  are told apart by USB socket: `/dev/serial/by-path/…`.

## Steps

1. **One mapping per console:** **Add mapping**, **Serial ↔ Network**, the console's port
   and settings, network mode `server`, protocol **`telnet`** (8-bit clean; a telnet
   client's BREAK reaches the serial line) and a port per console, for example `4001`,
   `4002`, … **More → Copy** on a row makes a disabled copy on the next free port: change
   its serial port and name, then start it.
2. **Access** (the form's **Clients and access**): **Allowed client IPs**; **Max
   connections** (1 by default); **Kick old client** lets a new client take the place of the
   oldest one (a
   session somebody left open) — with no allowed client IPs set, anybody who reaches the
   port can take it over, so set them; **Writer client IPs / CIDRs** let everybody else only
   watch.
3. **Create and save as default.**
4. **Connect with a telnet client** to the computer's address and the console's port. A
   BREAK: PuTTY's *Special Command → Break*, or `send brk` in telnet (it lasts 0.25 s
   unless the mapping's **BREAK length (ms)** says otherwise).
5. **Or use the browser:** **Console** on the row opens a terminal (xterm.js) with what
   the device sent last already in it. Operators type to the device. **Send BREAK** puts the
   line in the break condition for the same time; its **▾** has a long or repeated BREAK and
   [Linux SysRq](../user-guide/console.md#break-and-sysrq). The **DTR / RTS** menu plays the
   mapping's [named actions](../user-guide/console.md#dtr-rts-and-reset-patterns), such as a
   board's reset. For a
   device that sends a single-byte code page, set the mapping's **Console text encoding**
   (in **Trace and console**: ISO-8859-9, Windows-1254, CP857, ISO-8859-1, Windows-1252,
   CP437; UTF-8 by default).
6. **Keep the commands you type often:** the **Commands** panel next to the console keeps
   saved commands and step-by-step sequences (send, wait for a text, verify, delay,
   parameters such as `{ipaddr}`) that run on the server — on one mapping or several at
   once — and sends files with XMODEM / YMODEM.
7. Optional: **Content alerts** on a mapping (its form's **Alarms**) report a text, a
   regular expression or hex bytes in the traffic (a log line, a notification, an event in
   the history).

## Check that it works

- The telnet client and the browser console show the device's console; the row's
  **In / Out** counters grow.
- **History → Traffic history** lists each session: a telnet client with its address, a
  web console with the signed-in user, a command or sequence as a job with who started it.
  **History → Log** has the mapping's starts, stops and clients.
- A sequence's run keeps a transcript in its job.

## Limits

- **Telnet and raw TCP are plaintext.** Keep consoles on a management network with an
  allow-list, or give the mapping TLS (the client must speak TLS then).
- **Raw TCP has no in-band BREAK:** use `telnet` (or `rfc2217`) for consoles that need one.
- **Boards that reset on DTR:** on Linux the kernel raises DTR and RTS when a port is
  opened, so RTS/DTR `off` only shortens that pulse; a board that resets on DTR (an
  Arduino) resets at each open. On Windows a line set to `off` never pulses.
- **Viewers see the last output too**, with typed text that the device echoed. **Earlier output
  in the console (KB)** set to `0` in the mapping's form turns it off.
- The **Commands** panel is for operators and admins, on a console that types to the
  device (not a read-only mapping, not a Modbus gateway).
- The **bootloader environment** (reading and writing a board's U-Boot environment through
  its console) is a **Preview**: tested with Debian's U-Boot builds in QEMU and a simulator,
  not yet on real boards and vendor U-Boots; automatic resets are off until an admin sets
  one ([Bootloader environment](../user-guide/bootloader.md)).

## Reference

- [Usage](../user-guide/usage.md) · [Features: serial and network](../user-guide/features.md#serial-and-network)
- [Console commands and sequences](../user-guide/console.md) ·
  [Content alerts](../user-guide/content-alerts.md)
- [Traffic history of serial and network lines](../user-guide/line-history.md) ·
  [Traffic history](../user-guide/traffic-history.md#the-history-tab)
- [Security](../user-guide/security.md) · [Serial ports on Linux](../LINUX-SERIAL.md#device-names)
