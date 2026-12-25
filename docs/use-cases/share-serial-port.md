---
title: "Share a USB serial device over the network"
description: "Make a USB-serial adapter on a Windows or Linux computer a TCP port for other machines with ser2netweb: install, add a mapping, allow clients, check it works."
---

**🌐 [Türkçe](../tr/use-cases/share-serial-port.md) · [English](share-serial-port.md)**

# Share a USB serial device over the network

Goal: a device on a USB-serial adapter of one Windows or Linux computer becomes a TCP port
that programs on other computers connect to.

## Prerequisites

- A computer with the adapter plugged in: Windows 10/11 or Windows Server 2016 or newer
  (x64), or Linux — this page uses Debian, Ubuntu or 64-bit Raspberry Pi OS; the other
  systems are in [Install & run](../user-guide/install.md).
- The device's serial settings: baud rate, data bits, parity, stop bits, flow control.
- Linux: the account ser2netweb runs as must be in the serial devices' group (`dialout` on
  Debian, Ubuntu, Raspberry Pi OS, Fedora, RHEL and openSUSE; `uucp` on Arch, Manjaro and
  EndeavourOS). The packaged service runs as `ser2netweb` with the `dialout` group. Windows needs no extra
  privileges for COM ports.

## Steps

1. **Install ser2netweb and run it as a service.**
   - Windows, from an elevated prompt (the console asks once for the web UI's address):
     ```powershell
     winget install haliskilic.ser2netweb
     ser2netweb --install-service
     ```
     The service runs its own copy in `C:\Program Files\ser2netweb\`, which `winget upgrade`
     doesn't reach: after an upgrade, run `ser2netweb --install-service` again (it upgrades the
     service in place; [Windows](../WINDOWS.md#winget-scoop-and-chocolatey)).
   - Debian, Ubuntu, Raspberry Pi OS (64-bit), from the signed APT repository:
     ```bash
     sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
     sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
     sudo apt update
     sudo apt install ser2netweb
     sudo systemctl enable --now ser2netweb
     ```
     The web UI then listens on `127.0.0.1:8080`. To reach it from another computer, run
     `sudo systemctl edit ser2netweb`, add the lines below (use TLS on a network address)
     and `sudo systemctl restart ser2netweb`:
     ```ini
     [Service]
     Environment=SER2NETWEB_BIND_IP=0.0.0.0 SER2NETWEB_PORT=8080
     ```
2. **Open the web UI and set the admin password** on the first screen. Without a browser on
   that machine: `sudo -u ser2netweb ser2netweb --set-password admin` (Linux package).
3. **Add the mapping:** on the dashboard, **Add mapping**, type **Serial ↔ Network**. Pick
   the adapter under **Device** — on Linux preferably its `/dev/serial/by-id/…` name, which
   survives re-plugging — and set the serial parameters. Network mode `server`, protocol
   `raw`, a bind IP (`0.0.0.0` for IPv4, or **All interfaces (IPv4 + IPv6)**) and a TCP
   port, for example `4001`. Ticking **Find this device by its USB identity if its name
   changes** (in **Serial line**) keeps the right adapter when it comes back as another
   `ttyUSB` or COM number.
4. **Limit who may connect:** in the form's **Clients and access**, the mapping's **Allowed
   client IPs** (IPs or CIDRs), **Max connections** (1 by default), and **Read-only** when the
   clients only
   watch the device. For an encrypted link, give the mapping a TLS certificate and key in
   **TLS** (per-mapping TLS; with a client CA file it takes only clients with a
   certificate).
5. **Keep it:** **Create and save as default**. A change is live until it is saved as
   default, and a restart goes back to the default.
6. **Windows only — open the firewall** for other hosts (the service never gets the
   firewall's prompt):
   ```bat
   netsh advfirewall firewall add rule name="ser2netweb" dir=in action=allow program="C:\Program Files\ser2netweb\ser2netweb.exe" enable=yes
   ```
7. **Connect** from the other computer: the program opens a TCP connection to the
   computer's address and port `4001`. A program that can only open a COM port or a tty
   needs a client-side redirector: see
   [RFC 2217 server for virtual COM ports](rfc2217-virtual-com.md).

## Check that it works

- The mapping's row on the dashboard shows its live state; once the client sends and the
  device answers, its **In / Out** counters (the bytes read from and written to the device)
  grow.
- **Console** on the row shows what the device sends (operators can type to it); the hex
  view shows both directions.
- **History → Traffic history** lists the client's session with its address, when it
  started and how much it moved.
- A row that says `device missing`, or "Permission denied" with a hint naming the group,
  points at the adapter or the group: [Serial ports on Linux](../LINUX-SERIAL.md).

## Limits

- **Raw TCP is plaintext:** anyone on the network path can read and send. Keep the mapping
  on a trusted network with an allow-list, or use the mapping's TLS (the client must speak
  TLS then).
- **`raw` carries data only:** the serial settings are the mapping's, fixed on the server,
  and raw TCP has no in-band BREAK. A client that changes the baud rate, parity or RTS/DTR
  itself needs the `rfc2217` protocol; a telnet client's BREAK needs `telnet`.
- **Identical adapters without a serial number** (CH340, most PL2303) share one by-id name
  and one USB identity: bind those by USB socket (`/dev/serial/by-path`).
- **Other programs on the port (Linux):** the port lock keeps out programs that lock the
  same way, not a login prompt, ModemManager or programs that use no lock (see
  [Serial ports shared with other programs](../user-guide/usage.md#serial-ports-shared-with-other-programs-linux)).
- The snap reaches USB serial adapters only.

## Reference

- [Install & run](../user-guide/install.md) ·
  [Windows package managers](../user-guide/install.md#windows-package-managers-winget-scoop-chocolatey) ·
  [Package repositories](../user-guide/install.md#package-repositories-apt-dnf-zypper) ·
  [Requirements](../user-guide/install.md#requirements)
- [Usage](../user-guide/usage.md) · [Features: serial and network](../user-guide/features.md#serial-and-network) ·
  [Live and default settings](../user-guide/live-settings.md)
- [Security](../user-guide/security.md) · [Run as a service](../user-guide/service.md) ·
  [Traffic history](../user-guide/traffic-history.md)
- [Windows](../WINDOWS.md) ([Windows Firewall](../WINDOWS.md#windows-firewall)) ·
  [Serial ports on Linux](../LINUX-SERIAL.md) · [Virtual COM ports](../VIRTUAL-COM.md)
