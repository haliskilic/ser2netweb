---
title: "Troubleshooting and FAQ: ports, sign-in, CAN, updates"
description: "Short answers to common ser2netweb problems: a port in use, /dev/tty permissions, a web UI out of reach, a lost password, CAN adapters, updates and logs."
---

**🌐 [Türkçe](../tr/kilavuz/troubleshooting.md) · [English](troubleshooting.md)**

# Troubleshooting

The questions people ask most, each with a short answer and the page that goes deeper. Start
from what the dashboard shows under a mapping's state: it says in a sentence what went wrong
and what to do, and its tooltip, the mapping's log and `last_error` in `GET /api/v1/status`
keep the system's own text.

## Serial and network ports

### A mapping says the port is already in use

*The port is already in use by another program (or another mapping)*: something else listens
on the mapping's TCP or UDP port — another program, or another ser2netweb running on another
data folder. Find it (`sudo ss -lntup` on Linux, `netstat -ano` on Windows), then give the
mapping a free port or stop that program. A port below 1024 needs extra rights
([Ports below 1024](service.md#ports-below-1024)). In Docker every mapping's port must also be
published ([Ports and networking](../DOCKER.md#ports-and-networking)).

### The serial port is busy or another program has it

On Linux, *The serial device is busy: another program has it open* (`[Errno 16] Device or
resource busy`), or a note that another program has locked the port. The usual holders are
ModemManager on a `ttyACM*`, a login prompt or the kernel console, brltty, the classic
ser2net, minicom and picocom; `sudo fuser -v /dev/ttyUSB0` names the program that has it
open. Before a mapping uses a port, the dashboard's *Detected serial ports* marks one that is
the kernel console, runs a login prompt, may be probed by ModemManager or can't be opened by
ser2netweb's account ([Who has the port](../LINUX-SERIAL.md#who-has-the-port),
[Serial ports shared with other programs](usage.md#serial-ports-shared-with-other-programs-linux)).
On Windows, *No permission to open the serial device* (`Access is denied`) usually means that
another program has the COM port open: close it, then start the mapping again.

### Permission denied on /dev/ttyUSB0

`[Errno 13] Permission denied`: the account ser2netweb runs as is not in the device's group,
which the dashboard names — `dialout` on Debian, Ubuntu, Raspberry Pi OS, Fedora, RHEL and
openSUSE, `uucp` on Arch. `stat -L -c %G /dev/ttyUSB0` shows it; add the account to it
(`sudo usermod -aG dialout <account>`) and restart ser2netweb, as a group given while it runs
counts from its next start. The generic systemd units give the group with
`SupplementaryGroups=dialout` (on Arch, Manjaro and EndeavourOS set `uucp` with `sudo
systemctl edit ser2netweb`; the AUR package's unit has `uucp` already), and the Docker image
gives the container the device's group by itself. Never run ser2netweb as
root for this ([Groups](../LINUX-SERIAL.md#groups)).

### The serial device is missing or has another name

State *device missing* (`[Errno 2] No such file or directory`): the adapter is unplugged, not
there yet, or has another number after re-plugging (`ttyUSB0` → `ttyUSB1`). Choose a stable
name, `/dev/serial/by-id/…`, or tick *Find this device by its USB identity if its name changes*
in the mapping's *Serial line* section: ser2netweb then finds the adapter under its new name
([Device names](../LINUX-SERIAL.md#device-names)).

### Everything sent to the device comes back

What you type shows twice, or a program gets its own request in front of each answer: the
two-wire RS-485 adapter returns what it sends. Set **The adapter returns what is sent (echo)** to
**Yes** in the mapping's *Serial line* section, under *RS-485*. A Modbus gateway notices it by
itself ([The adapter's echo](../MODBUS-MQTT.md#the-adapters-echo)). If the device itself echoes
(a login prompt, a modem), leave the setting alone.

## Web UI and sign-in

### The web UI can't be reached from another computer

By default the web UI listens on `127.0.0.1` only: a first start in a console and the Windows
`--install-service` ask for the address, a package, Homebrew and the snap start on
`127.0.0.1:8080`. Change it with
`ser2netweb --reconfigure` (it asks again), `SER2NETWEB_BIND_IP` and `SER2NETWEB_PORT` (they
win over `config.json` at every start; `*` is every interface,
[Environment variables](command-line.md#environment-variables)), for a systemd service
`sudo systemctl edit ser2netweb` ([Run as a service](service.md)), for the snap
`sudo snap set ser2netweb bind-ip=0.0.0.0`, for the Windows service
`--install-service --reconfigure` ([Windows](../WINDOWS.md#changing-the-admin-ui-address)).
Then:

- **Windows Firewall** keeps other computers away from a service until a rule allows it;
  `--install-service` prints the command ([Windows Firewall](../WINDOWS.md#windows-firewall)).
- **Docker:** inside the container the UI listens on `0.0.0.0`; publish its port
  (`8080:8080`) ([Ports and networking](../DOCKER.md#ports-and-networking)).
- *This machine has no such address to listen on: check the bind IP*: the address is not
  this computer's (any more).
- With admin TLS the address begins with `https://`.

Turn TLS on before the UI is reachable from a network ([Security](security.md)).

### The browser warns about the certificate, or opens only https://

A self-signed certificate (Settings → *Admin TLS (HTTPS)* → *Generate a self-signed
certificate*) makes browsers warn until they trust it; a certificate from a CA doesn't. One
that looks expired or not valid yet may come from a wrong server clock
([Time synchronisation](service.md#time-synchronisation)). Once a browser trusted the UI's
certificate under a host name, HSTS keeps it on `https://` for that name, also for other
plain-HTTP pages there: before switching TLS off, set *HSTS max-age* to 0 and open the UI once
([Security](security.md)).

### The first page asks for a one-time code

A new installation reached under another host name than its IP address or `localhost` (a
reverse proxy, the Docker host's name) asks for the code in `setup-code.txt` in the data
folder, so that no other web page can claim it. Open it by IP address or `localhost`, type the
code, or set the first password on the server with `ser2netweb --set-password admin`
([Install & run](install.md)).

### I lost the admin password or the authenticator

`ser2netweb --set-password NAME` on the server sets a new password for a local account (asked
twice; a name that doesn't exist yet becomes an admin), turns its two-factor sign-in off and
signs it out everywhere — also while ser2netweb runs. Run it with the service's `--data-dir`
and as the account ser2netweb runs as: for a package `sudo -u ser2netweb ser2netweb
--set-password admin`, in Docker
`docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin`.
Another admin can set a new password or turn two-factor sign-in off under Settings →
*Users* ([Security](security.md), [Docker](../DOCKER.md#first-admin-and-account-recovery)).

### I was signed out, or see "CSRF validation failed. Reload the page."

An upgrade or a restart signs nobody out: sign-ins are signed with the session key in
`config.json`, which both keep. A session ends after the *Session lifetime* (Settings → *Web UI
access*, 8 hours by default), with *Sign out everyone* or `ser2netweb --sign-out-all`, with a
new password, or when an admin signs the account out; the page says so, and signing in again
leads back to it. *CSRF validation failed. Reload the page.* means the page holds an older
token than the browser — every sign-in and sign-out, also in another tab, makes a new one:
reload the page. A dashboard left open across an upgrade reloads itself. Behind a reverse
proxy, *Refused: this request was sent by a page of another web site* means that the proxy
doesn't pass on the address the browser used
([Reverse proxy](../REVERSE-PROXY.md#when-something-doesnt-work)).

## Configuration

### A change is gone after a restart

Since 3.4.0 a change of a mapping or a CAN bus — from the web UI, the REST API or another
cluster node — is *live*: it runs at once, and the next start runs the *default* that
`config.json` keeps. Keep a change with *Save as default* (the row's **More** menu, or the
banner above the lists; `POST /api/v1/mappings/{id}/save-default`). The rows mark live
changes, and the ones not saved are named in the log when ser2netweb stops
([Live and default settings](live-settings.md)).

### An edit of config.json has no effect

ser2netweb reads `config.json` at its start and then works from its copy in memory. After an
edit, have it read the file again, without a restart: `systemctl reload ser2netweb`,
`ser2netweb --reload` with the same `--data-dir`, SIGHUP, or Settings → *Configuration
backups* → *Reload config.json*. A file that doesn't validate changes nothing, and `all.log`
says why. Reload before saving anything in the web UI: a save writes the configuration in use
(the edited file is kept in `backups/`) ([Configuration & state files](configuration.md)).

## CAN buses

### A CAN adapter is not found

**Linux:** an adapter with a SocketCAN driver shows in `ip -details link show` (`can0`); the
bus's backend `socketcan` (what the default `auto` means on Linux) uses it. A Kvaser Leaf v3's
kernel driver (`kvaser_usb`; on Ubuntu in `linux-modules-extra-$(uname -r)`) knows it from
Linux 6.9 on (Ubuntu 24.04: the HWE kernel). On an older kernel use Kvaser's own SocketCAN
driver package for it, or Kvaser's linuxcan with the backend `pythoncan`: linuxcan blacklists
`kvaser_usb`, so while it is installed the adapter has no `can0`. Load `can_raw` (`sudo
modprobe can_raw`) when the health report says CAN sockets can't be opened. Changing the bit
rate needs the root helper or systemd-networkd. Docker sees `can0` only on the host network;
the snap needs `sudo snap connect ser2netweb:can-bus`.

**Windows:** install Kvaser Drivers for Windows (CANlib); the bus's form then lists the CANlib
channels with their serial numbers (a pip install needs `ser2netweb[can]`). A channel another
program opened first (CanKing, another CANlib tool) keeps that program's bit rate: close it, or
start ser2netweb first.

More: [Requirements](../CAN.md#requirements) and [Troubleshooting](../CAN.md#troubleshooting)
in *CAN buses in depth*, [CAN buses in Docker](../DOCKER.md#can-buses).

## Services and containers

### The Windows service doesn't start

`--install-service` waits until the service runs and reports one that stops while it starts,
with its exit code. The reason is in the service's data folder (`C:\ProgramData\ser2netweb\` by
default): `all.log` (a `config.json` that can't be read, an admin UI address in use or not on
this computer, a TLS file that can't be loaded) and `service.log` (what Python reports), and in
Event Viewer → *Windows Logs* → *Application*, source `ser2netweb`. Several instances need
each its own `--service-name` and data folder
([When the service doesn't start](../WINDOWS.md#when-the-service-doesnt-start)).

### Docker: the container doesn't start, or doesn't see the serial device

A device under `devices:` that is missing at start (an adapter unplugged at boot) keeps Docker
from starting the container, and an adapter that got another number isn't seen inside: use
the hot-plug variant of the compose file (the host's `/dev`, device cgroup rules and
`--group-add` with the host's serial group ID). A device under another name inside the
container needs `--group-add "$(stat -L -c %g /dev/ttyUSB0)"`. Docker Desktop on Windows and
macOS passes no USB device reliably: run ser2netweb natively there
([Serial devices](../DOCKER.md#serial-devices)).

## Updates

### No update is offered

Settings → *Updates* shows the mode and what the last check found. The check runs 15 to 45
minutes after a start and then every 24 hours; *Check now* checks at once, and
`ser2netweb --check-update` from the command line (exit code 0: up to date, 2: a newer release,
1: the check failed or the release was refused). Nothing is offered in the mode *Off*, for a pre-release or a version that
is not newer, or for a release whose files don't agree (*refused*). GitHub answers 60 API
requests an hour per address; a check that reached that limit waits. Without internet access,
take the release from a folder, a web server or another cluster node. Packages (`.deb` /
`.rpm`, winget, Homebrew, Docker, …) are updated by their own tool: the banner shows the
command instead of *Install*, and a distribution's package may come later
([Updates](updates.md)).

### An update failed or was rolled back

The new version checks itself at its first start; when it doesn't run as the one before did,
the version before is put back (*rolled back*), and Settings → *Updates*, the dashboard and the
notification *Update failed* say why. Each step is in `updates/update.log` in the data folder
(the Windows service), in `journalctl -u ser2netweb-update` (the Linux binary) and in
`all.log`. A version whose installation failed is not downloaded again by itself; an admin can
try it again. To go back by hand: [Updates](updates.md); what an upgrade changes:
[Upgrading](upgrading.md).

## Data and logs

### The traffic history deletes old records, or the disk fills up

Each line's history is circular: once it reaches its size (100 MB by default), its oldest
records go. The history also keeps free space on the data disk — the floor where trace files
and CAN recordings pause (256 MB, 5 % of a larger disk, at most 1 GB) plus 2 % of the disk (64
to 288 MB, never more than an eighth of the disk) — and below it deletes the oldest segments of
all lines first (`all.log` says so). Settings → *Traffic history* shows what the histories take
against the disk and warns when their sizes don't fit: lower the default or a line's size, or
turn a line's history off ([Traffic history](traffic-history.md#sizes-and-settings)).

### An SFTP archive destination says "no host key type in common with the server"

ser2netweb's SFTP archive destinations no longer accept SHA-1 RSA signatures (`ssh-rsa`),
which SSH has phased out: asyncssh 2.25 and later, in the executables, the Docker image and
the `.deb` / `.rpm` from 3.12.0 on, and in a `pip install` that gets it. A server with only an
RSA host key that it signs only that way (OpenSSH before 7.2 or Dropbear before 2020.79 with no
Ed25519 or ECDSA host key, for example on an old NAS or router) has no host key type in common
with them, and *Test connection* and the uploads say so. Either:

- update the server: OpenSSH 7.2 and later sign the same RSA key with SHA-2 (`rsa-sha2-256`),
  and the confirmed key goes on working; or
- give it an Ed25519 or ECDSA host key, where its SSH server has them (OpenSSH:
  `ssh-keygen -t ed25519 -f /etc/ssh/ssh_host_ed25519_key`, a `HostKey` line for it in
  `sshd_config`, then restart sshd). A destination that confirmed the RSA key says the server
  offers it only with SHA-1 signatures and shows the new key with its fingerprint: confirm it
  only if it is the key the server was given — compare the fingerprint with the server's own —
  in the destination's form (*Edit*, then *Test connection*; the password or key typed again).

An RSA private key is refused by such a server the same way (*the server refused the user
name, password or key*): sign in with an Ed25519 or ECDSA key, or a password
([Archive destinations](archives.md)).

A destination that confirmed an Ed25519 or ECDSA key says *the server no longer shows a host
key of the confirmed type (…)* when the server shows no key of that type any more: nothing is
sent. Check on the server that its keys were changed on purpose (`ssh-keygen -lf` on its
`/etc/ssh/ssh_host_*_key.pub`); the way out today is to delete the destination and add it
again, then confirm the server's new key there. The destination added again sends the history
still kept once more, as new files beside the old ones.

### Where are the logs?

In the data folder (the default of each installation: `--data-dir` in
[Command-line options](command-line.md#command-line-options)):

- `all.log` — what ser2netweb does, also on the standard output (`journalctl -u ser2netweb`,
  `docker logs ser2netweb`);
- `audit.log` — sign-ins, changes, who did what: Settings → *Audit log*;
- `logs/<id>.log` — a mapping's own: **History** → *Log*; `logs/can/<id>.log` — a CAN bus's:
  the *Log* tab of its page;
- the Windows service's `service.log` and Event Viewer; `updates/update.log` for updates.

More: [Configuration & state files](configuration.md).

### How do I report a bug?

Open an issue on [GitHub](https://github.com/haliskilic/ser2netweb/issues/new/choose) with the
*Bug report* form: what happened and the steps that lead there, the output of
`ser2netweb --about`, how it is installed, the mapping's state and hint, and the lines of
`all.log` and of the mapping's log around the error. Mask IP addresses, user names and serial
numbers you don't want to publish, and never paste a password, an API token or the cluster
key. Questions and ideas go to [Discussions](https://github.com/haliskilic/ser2netweb/discussions);
a security problem is reported privately ([SECURITY.md](../../SECURITY.md)).

---

**Next:** [Install & run](install.md) · **Related:** [Serial ports on Linux](../LINUX-SERIAL.md) · [Security](security.md) · [Configuration & state files](configuration.md) · [Upgrading](upgrading.md)
