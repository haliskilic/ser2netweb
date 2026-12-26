---
title: "RFC 2217 server for virtual COM ports"
description: "Serve a serial port over RFC 2217 with ser2netweb: pySerial, ttynvt on Linux or com0com with hub4com on Windows give a remote program a local COM or tty port."
---

**🌐 [Türkçe](../tr/use-cases/rfc2217-virtual-com.md) · [English](rfc2217-virtual-com.md)**

# RFC 2217 server for virtual COM ports

Goal: a program on another computer opens a local COM port, a tty or pySerial's
`rfc2217://` address, and the baud rate, parity, RTS and DTR it sets reach the remote serial
device.

## Prerequisites

- ser2netweb installed on the computer with the serial device, and its web UI open (see
  [Share a USB serial device over the network](share-serial-port.md), steps 1–2).
- On the client, one of: pySerial (Python programs); ttynvt (Linux: a CUSE character device,
  free and open source — build it from its source where the distribution doesn't package
  it); com0com with hub4com's `com2tcp-rfc2217.bat` (Windows, free); or a commercial virtual
  COM driver that speaks RFC 2217.

## Steps

1. **Add the mapping:** **Add mapping**, **Serial ↔ Network**, the serial port and its
   parameters (the starting values: the client changes them), network mode `server`,
   protocol **`rfc2217`**, a TCP port, for example `4001`. Set **Allowed client IPs** (in
   **Clients and access**).
2. **Choose what a client leaves behind** (the form's **Data handling** and **Connections**):
   - by default the settings a client made stay on the port after it leaves, until the port
     is reopened;
   - **Restore the serial settings when the RFC 2217 client leaves**
     (`options.rfc2217_restore_on_disconnect`) puts back the mapping's baud rate, data bits,
     parity, stop bits and flow control, so the next client, the web console, MQTT and a
     trace see what the mapping says (RTS/DTR are left as they are);
   - **Disconnect clients while the serial device is unavailable**
     (`network.disconnect_without_device`, off by default) lets a virtual-COM redirector see
     an unplugged adapter instead of staying connected.
3. **Create and save as default.**
4. **Connect the client** (`HOST` is the ser2netweb computer):
   - pySerial, no driver:
     ```python
     import serial
     ser = serial.serial_for_url("rfc2217://HOST:4001", baudrate=19200, timeout=1)
     ser.write(b"hello")            # travels to the remote serial device
     print(ser.read(16))
     ser.baudrate = 115200          # applied on the remote port over RFC2217
     ```
   - Linux, a real tty for programs that open `/dev/tty*`:
     ```bash
     sudo ttynvt -n ttyNVT0 -S HOST:4001     # rfc2217 mapping on HOST:4001 -> /dev/ttyNVT0
     ```
     Point the program at `/dev/ttyNVT0` and give your user access to it as to a serial port.
   - Windows, a real `COMx`: create a linked pair with com0com's setup (for example
     `COM10` ↔ `CNCB0`), then in hub4com's folder:
     ```bat
     com2tcp-rfc2217.bat \\.\CNCB0 HOST 4001
     ```
     The program opens `COM10`; its baud rate, parity, RTS and DTR reach the device.
   - Commercial drivers: point them at the mapping's port; they create the COM port and
     do the redirection ([the list](../VIRTUAL-COM.md#3-windows--a-real-comx-for-legacy-apps)).

## Check that it works

- In pySerial, `ser.baudrate = 115200` is applied on the remote port. A setting the port
  can't take is answered with the current one: pySerial raises
  `ValueError: remote rejected value`, and the connection stays up.
- The mapping's **In / Out** counters grow on the dashboard, and **History → Traffic
  history** shows the RFC 2217 client's session.
- Unplug and re-plug the adapter: the client stays connected while ser2netweb reopens the
  port, and the reopened port gets the client's settings back (unless the mapping
  disconnects clients while the device is away).

## Limits

- **Not with socat:** socat needs a `raw` mapping; the negotiation bytes of an `rfc2217` (or
  `telnet`) mapping would reach the program as data. com0com's older `com2tcp --telnet`
  speaks plain telnet: data gets through, but the program's settings never reach the port.
- A client can't set inbound-only, DCD, DTR or DSR flow control: such a request is answered
  with the current setting. Flow control is one mode at a time.
- com0com's last release is from 2018: on a Secure-Boot Windows 10/11 you may need its
  signed build or to allow its test certificate.
- Like raw TCP, the connection is plaintext unless the mapping uses TLS: keep it on a
  trusted network and limit the allowed client IPs.
- Toggling RTS/DTR resets many boards (ESP32, Arduino auto-reset); that is why the restore
  option leaves them alone.

## Reference

- [Virtual COM ports](../VIRTUAL-COM.md) ·
  [Which protocol?](../VIRTUAL-COM.md#which-protocol) ·
  [Pairing two machines](../VIRTUAL-COM.md#pairing-two-machines-no-client-driver-at-all)
- [Features: serial and network](../user-guide/features.md#serial-and-network) ·
  [Usage](../user-guide/usage.md) · [Security](../user-guide/security.md)
- [Share a USB serial device over the network](share-serial-port.md)
