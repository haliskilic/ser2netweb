---
title: "Run as a service: systemd, Windows, Docker"
description: "Run ser2netweb at start-up: Docker, systemd units, the Windows service, ports below 1024, several instances on one machine, time sync, upgrading from 2.9.x."
---

**🌐 [Türkçe](../tr/kilavuz/service.md) · [English](service.md)**

# Run as a service

Running ser2netweb at start-up: Docker, systemd, the Windows service, and the details around them.

- **Docker:** official `Dockerfile` + `docker-compose.yml` (see [Install & run → Docker](install.md#docker) and
  [`docs/DOCKER.md`](../DOCKER.md)) — `restart: unless-stopped`, `init: true` and
  `stop_grace_period: 180s` (a stop reaches ser2netweb, which finishes within that: usually
  in seconds, longer only while a bootloader job saves or power-on requests of webhook
  resets wait — [Bootloader environment](bootloader.md)), `/data` volume. A plain
  `docker run` needs `--restart unless-stopped --init --stop-timeout 180` for that (an
  existing container: `docker update --restart unless-stopped ser2netweb`).
- **Linux (systemd):** three units — `ser2netweb.service` (a source checkout),
  `ser2netweb-standalone.service` (the Linux binary) and the template `ser2netweb@.service`
  (several instances). All run ser2netweb as a dedicated unprivileged user (`ser2netweb`, in
  the `dialout` group for the serial ports), restart it 3 s after a failure and sandbox it
  (read-only system, own `/tmp`, a system call filter). **Do not run it as root.**
  `systemctl reload ser2netweb` (or `ser2netweb@<name>`) reads `config.json` again (see
  [Configuration & state files](configuration.md)). Up to 2.9.x the units, the user and the folders were called
  `ser2net` (`ser2net.service`, `/opt/ser2net`, `/var/lib/ser2net`), as the classic ser2net
  daemon's package names its own: *Upgrading from 2.9.x* below moves such an install over.
  On Arch, Manjaro and EndeavourOS the serial group is `uucp` and there is no `dialout`
  group (the unit would fail with `status=216/GROUP`): set it with
  `systemctl edit ser2netweb` (`[Service]`, `SupplementaryGroups=`, then
  `SupplementaryGroups=uucp`; `ser2netweb.service`'s comment has it). `ser2netweb-install.sh`
  stops on such a system (it needs a `dialout` group): install the binary by hand there.
  When a port doesn't open: [`docs/LINUX-SERIAL.md`](../LINUX-SERIAL.md).
  - *Source checkout* in `/opt/ser2netweb`: `packaging/systemd/ser2netweb.service`.
    ```bash
    sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo git clone https://github.com/haliskilic/ser2netweb.git /opt/ser2netweb
    sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
    The first start makes `data/` and `lib/` for the `ser2netweb` user and installs the
    bundled dependencies into `lib/` (offline). It needs Python 3.10 or newer as
    `/usr/bin/python3`: on RHEL / AlmaLinux / Rocky 8 and 9 and Debian 11 point
    `ExecStart=` at a newer interpreter (RHEL: `dnf install python3.11`, then
    `/usr/bin/python3.11`) or use the binary.
  - *Standalone binary*: `ser2netweb-standalone.service` (attached to every release, and in
    `packaging/systemd/`), installed as `ser2netweb.service`; its data is in `/var/lib/ser2netweb`,
    which systemd makes. `ser2netweb-install.sh` (attached to every release too) does it all:
    download `ser2netweb-linux-x64` (or `-arm64`), `ser2netweb-standalone.service`,
    `ser2netweb-install.sh` and `SHA256SUMS` into one folder, then
    ```bash
    sudo sh ser2netweb-install.sh                         # the web UI on 127.0.0.1:8080
    sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080   # or on the network (use TLS there)
    ```
    It checks the files against `SHA256SUMS` and that the binary runs on this machine,
    creates the `ser2netweb` user and `/var/lib/ser2netweb`, installs the binary as
    `/usr/local/bin/ser2netweb` and the unit as `/etc/systemd/system/ser2netweb.service`,
    enables and starts the service and waits until it answers. With it come the units of the
    updater, which installs a new release an admin chooses in Settings → *Updates*
    (*Updates*, *Linux binary: the updater*; `--no-self-update` leaves them out). Run it again
    with a newer release to upgrade (the data stays; a running root helper for the CAN buses,
    `ser2netweb-helper.service`, is restarted too); `--uninstall` removes the service, the
    updater, that helper and the binary (the data and the user stay). It won't hide another
    `ser2netweb.service` (a package's, a
    source install in `/opt/ser2netweb`) unless you stop that one and pass
    `--replace-unit`; where `/tmp` is mounted `noexec` it has the binary unpack itself in
    `/var/cache/ser2netweb` instead (a drop-in). `--root DIR` only stages the files under DIR.
    The same by hand:
    ```bash
    sudo install -m 0755 ser2netweb-linux-x64 /usr/local/bin/ser2netweb
    sudo useradd --system --user-group --home-dir /var/lib/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo cp ser2netweb-standalone.service /etc/systemd/system/ser2netweb.service
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
  - *The `.deb` / `.rpm` package* (*Linux packages*): the binary's unit as
    `/usr/lib/systemd/system/ser2netweb.service` with `/usr/bin/ser2netweb`, the account and
    `/var/lib/ser2netweb` are installed with it; `sudo systemctl enable --now ser2netweb`
    starts it. What follows (`systemctl edit`, `sudo -u ser2netweb …`) applies to it as well.
  - The web UI listens on `127.0.0.1:8080` until you say otherwise. To reach it from the
    network, run `sudo systemctl edit ser2netweb`, add the lines below (use TLS on a network
    address, see [Security](security.md)) and `sudo systemctl restart ser2netweb`:
    ```ini
    [Service]
    Environment=SER2NETWEB_BIND_IP=0.0.0.0 SER2NETWEB_PORT=8080
    ```
    Set the first password in the browser, or with `--set-password` (the table under
    Security). Run such commands as the `ser2netweb` user (`sudo -u ser2netweb …`): the
    account commands (`--set-password`, `--sign-out-all`, `--reload`) switch to the data
    directory's owner by themselves when run as root, but a start or `--reconfigure` as
    root would leave files the service can't read. Logs:
    `journalctl -u ser2netweb` and `all.log` in the data directory.
  - Several instances: the template `packaging/systemd/ser2netweb@.service` (below).
  - Optional: the drop-in `packaging/systemd/ser2netweb.service.d/notify.conf` (`Type=notify`,
    `WatchdogSec=120`) makes systemd count ser2netweb as started only once its mappings run
    and its UI listens (or tries again to), and restart it when its event loop stops
    answering. Neither unit nor `ser2netweb-install.sh` installs it, and it is not a release
    file (take it from the source tree):
    ```bash
    sudo mkdir -p /etc/systemd/system/ser2netweb.service.d
    sudo cp packaging/systemd/ser2netweb.service.d/notify.conf /etc/systemd/system/ser2netweb.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart ser2netweb
    ```
    (an instance: `ser2netweb@.service.d`). Remove it before going back to a version before
    2.9.0, which never reports ready.
- **Windows:** nothing else needed. From an elevated ("Run as administrator") prompt:
  ```bat
  ser2netweb-windows-x64.exe --install-service
  ```
  The exe copies itself to `C:\Program Files\ser2netweb\` (admin-only, so a standard user
  can't replace the file the service runs as SYSTEM) and keeps its data in
  `C:\ProgramData\ser2netweb\` (both writable by SYSTEM and Administrators only). The
  service, `ser2netweb`, starts at boot, needs no signed-in user
  (LocalSystem) and restarts 5 s after it crashes or exits with an error; the console asks
  once for the UI address. Remove it with `--uninstall-service` (the data folder is kept,
  with the configuration, backups, logs, audit log and traces: the last line names it, and
  what else is in it, before you delete it);
  run several instances via `--service-name`. Stop/start: `sc stop ser2netweb` /
  `sc start ser2netweb` or *Services* (services.msc). Re-running `--install-service` from a
  newer exe upgrades it in place and keeps the data directory the service uses. Over 2.x's
  service (called `ser2net`, in `C:\Program Files\ser2net\` and `C:\ProgramData\ser2net\`)
  the same command moves it over: it stops it, installs `ser2netweb` (moving the data to
  `C:\ProgramData\ser2netweb\` when it was in 2.x's default place), deletes the old service
  once the new one runs and puts it all back if it doesn't; the old firewall rule then
  needs replacing (docs/WINDOWS.md, *Upgrading from 2.x*). The service is *Running* once
  its UI listens (*Starting* until then), so
  `--install-service` reports a service that stops while it starts (with its exit code and
  where to look) instead of success. **[`docs/WINDOWS.md`](../WINDOWS.md)** covers the
  firewall rule you need to reach it from other hosts, changing the address, upgrading and
  the SmartScreen warning on unsigned builds. Use the service for production: a console
  window can be closed or signed out of. A click into a console window (QuickEdit) pauses
  its output until Esc or Enter; ser2netweb keeps forwarding meanwhile, only the console's
  lines wait (and past a limit are dropped and counted; `all.log` has them all).
- **Start order:** the admin UI comes first. Its TLS pair must load, or the start stops
  (with the reason in `all.log`) before any serial port is opened, so a restart policy
  can't reset DTR-sensitive boards in a loop. Its port is taken before the mappings start:
  a mapping on the UI's address and port shows `error` instead of keeping the UI out. When
  the UI's own address can't be used (another program has the port, or the IP is not
  assigned yet at boot), the mappings start anyway and the UI tries again, at most 30 s
  apart (`all.log` says so). A mapping can't be saved on the UI's TCP address and port, nor
  a UDP one on the cluster's discovery port while discovery is on (form, REST API, cluster,
  import; a copy's port skips them).
- **A stuck event loop is restarted.** All mappings and the web UI run on one event loop.
  When a call blocks it, ser2netweb writes every thread's stack to `hang.log` in the data
  directory and exits (code 70) after 90 s, so the restart policy (Docker, systemd, the
  Windows service) starts it again; the next start keeps the file as `hang.log.1` and says
  so in `all.log`. `SER2NETWEB_LOOP_WATCHDOG=<seconds>` changes the limit (at least 10), `0`
  switches it off. 90 s is far above what a busy instance needs to get back to its loop (about a
  second), and a machine that slept or a container that was paused is not counted.
  `/metrics` has the loop's lag (`ser2net_event_loop_lag_seconds`). `/healthz` answers
  `ok` while the loop runs and is only a liveness check: Docker marks a container that
  stops answering *unhealthy* but restarts nothing for it; under Kubernetes use it as a
  liveness probe with room for a busy moment, e.g.
  `livenessProbe: {httpGet: {path: /healthz, port: 8080}, periodSeconds: 30,
  timeoutSeconds: 5, failureThreshold: 4}` (add `scheme: HTTPS` with TLS).
- **Many mappings:** a running mapping keeps about three files open (its serial port, its
  listener and its log), plus one per connected client. At start ser2netweb raises its soft
  open-file limit toward the hard limit (at most 65536) and logs the result (`open files:
  …`); the systemd unit sets `LimitNOFILE=65536`, and a low hard limit in Docker is raised
  with `--ulimit nofile=65536`. The start-up log warns when the configured mappings need
  close to the limit.
- **Many connections on Windows:** the event loop ser2netweb uses there (`select()`) watches at
  most 512 sockets (listeners, clients, the UI's connections). Near that, new connections
  are refused with a log line, and the service keeps running. The environment variable
  `SER2NETWEB_WINDOWS_LOOP=proactor` (for the service: a system environment variable) switches
  to the proactor loop, which has no such limit; it is new, so test serial timing (e.g.
  Modbus RTU) with it before relying on it. The start-up log names the loop in use.
- **Serial writes on Windows** wait for the device, as on Linux: at most 8 KiB per port are
  handed to the driver at a time, so a fast network sender is slowed to the serial line's
  speed instead of filling the driver's queue. A port with no traffic for a second is
  polled every 10 ms instead of every 0.5 ms, and at once again every 0.5 ms when data comes
  or goes (a reply after a request is not delayed). Should a serial driver misbehave with this,
  `SER2NETWEB_WINDOWS_SERIAL=pyserial` (for the service: a system environment variable) goes
  back to how pyserial writes (no pacing); please report the adapter and driver.

## Upgrading from 2.9.x

The units, the user and the folders have new names; the data
stays as it is (the Prometheus metric names, `config.json` and the cluster protocol are
unchanged too). Leave the classic ser2net daemon's `ser2net.service` alone (its package
lives in `/usr/lib/systemd/system`), and remove only what an old install of this
project put in `/etc/systemd/system`.

- *The binary installed with `ser2net-install.sh`*: download the new release's files
  (as above) and run `sudo sh ser2netweb-install.sh`. It recognises 2.9.x's
  `ser2net.service` by its content (never by its name: the classic daemon's has it too),
  stops and disables it, moves `/var/lib/ser2net` to `/var/lib/ser2netweb` for the new
  `ser2netweb` user, keeps the `--listen` address and moves your drop-ins of the old unit
  along (check them for the old names), and once the new service answers removes the old
  unit and `/usr/local/bin/ser2net` (only when it says it is 2.9.x's binary). It changes
  nothing when `/var/lib/ser2netweb` already holds data too, and a `ser2net.service` it
  doesn't recognise is left alone. The user `ser2net` stays unless you add
  `--remove-old-user`, which keeps it anyway while the classic daemon is installed or
  anything runs as it. If the new service doesn't come up, the script says how to go
  back to 2.9.x.
- *A source checkout in `/opt/ser2net` with `ser2net.service`*: either keep it as it is
  (`ser2net.py` still starts 3.x, so `sudo git -C /opt/ser2net pull` and
  `sudo systemctl restart ser2net` upgrade it under the old names), or move it over:
  ```bash
  sudo systemctl disable --now ser2net
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/data /opt/ser2netweb/lib
  sudo rm /etc/systemd/system/ser2net.service      # this checkout's unit only
  sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
  ```
  Drop-ins made with `systemctl edit ser2net` (a listen address, `uucp`, ports below
  1024) are in `/etc/systemd/system/ser2net.service.d/`: move them first
  (`sudo mv /etc/systemd/system/ser2net.service.d /etc/systemd/system/ser2netweb.service.d`).
- *Instances of `ser2net@.service`* share one checkout, which the new unit expects in
  `/opt/ser2netweb`, with the `ser2netweb` user. So stop every instance first, then move the
  checkout and install the bundled dependencies once (the new unit starts with
  `--no-bootstrap`). When `ser2net.service` runs from this checkout too, stop the instances
  (the first line), do the bullet above, which moves it, and leave out the `useradd` and `mv`
  lines here:
  ```bash
  sudo systemctl disable --now ser2net@line1 ser2net@line2    # every instance
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo install -d /opt/ser2netweb/lib
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/lib
  sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py
  sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb@.service /etc/systemd/system/
  ```
  Then for each instance (here `line1`):
  ```bash
  sudo mkdir -p /var/lib/ser2netweb /etc/ser2netweb
  sudo mv /var/lib/ser2net/line1 /var/lib/ser2netweb/line1
  sudo mv /etc/ser2net/line1.env /etc/ser2netweb/line1.env    # if it has one
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb@line1
  ```
  systemd hands the moved folder to the `ser2netweb` user at the first start
  (`StateDirectory=`). `/etc/ser2net/` is also the classic daemon's folder: move only
  the `<name>.env` files. Once no instance is left, `sudo rm
  /etc/systemd/system/ser2net@.service`.
- The old `ser2net` user can go once nothing runs as it any more (`sudo userdel
  ser2net`), unless the classic ser2net daemon is installed: its package may use an
  account of that name too.

## Ports below 1024

**Ports below 1024** (Modbus/TCP's 502, the web UI on 80 or 443): Linux lets only root,
or a process with the `CAP_NET_BIND_SERVICE` capability, listen on them, and both units
run ser2netweb as an unprivileged user. A mapping on such a port then fails with a hint on
the dashboard, and an admin UI port below 1024 gets a start-up warning (the web UI can't
start). To allow them, give the service that one capability with
`sudo systemctl edit ser2netweb`, then `sudo systemctl restart ser2netweb`:
```ini
[Service]
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
```
It works with the units' `NoNewPrivileges=true`; whoever may edit mappings can then
listen on any free port below 1024. `setcap cap_net_bind_service=+ep` on python3 does not
help (`NoNewPrivileges` ignores file capabilities) and would give that right to every
Python program on the machine. Or use port 1024 or above. Docker on the host network:
`SER2NETWEB_LOW_PORTS=1` ([`docs/DOCKER.md`](../DOCKER.md#ports-and-networking)).

## Several instances on one machine

Each instance needs its own:

- **data directory** (`--data-dir`): a second ser2netweb on the same one stops at start. Don't
  copy a data directory to make another instance — the copy has the same cluster identity
  (the fleet view then shows a "copy of this installation" warning) and session key:
  start the new one empty and import the mappings (**Settings → Mappings export / import**).
  An instance whose folder is inside another one's (a named Windows service in
  `C:\ProgramData\ser2netweb\`, `ser2netweb@<name>` next to a package's `/var/lib/ser2netweb`)
  can't have the name of a folder that one keeps for itself (`backups`, `bootenv`, `can`,
  `history`, `jobs`, `logs`, `tls`, `traces`, `transfers`, `updates`, `admin-requests`): it
  would remove the instance's files as its own left-overs. `--install-service` refuses such
  a name; for systemd pick another one yourself.
- **web UI port:** the console picker (first start, `--reconfigure`, `--install-service`)
  tries the port it offers and, when another program (another instance) has it, says so
  and offers the next free one; a choice you type is kept. A first start without a terminal
  (a service, a container) keeps its port and logs the warning. A UI whose port is taken
  starts its mappings anyway and keeps trying the port until it is free. Without the picker:
  `SER2NETWEB_BIND_IP` + `SER2NETWEB_PORT`.
- **mapping ports and serial devices:** a TCP/UDP port and a serial device belong to one
  instance. A mapping saved while another program holds its port or device is kept, and the
  UI says why it didn't start; it is tried again, and starts once its port is free.
- **name:** **Settings → Admin interface → Name of this instance** (or
  `SER2NETWEB_NODE_NAME`) — notifications, the browser tab, the top bar and the fleet view
  then say which instance it is.
- imported mappings that publish to MQTT need **ids** of their own: a client id that is
  set, and a Sparkplug edge node id (the mapping's name when blank) — a broker drops a
  client whose id another one takes over, and two Sparkplug nodes of one id in a group
  confuse its host application.

The browser keeps each instance's sign-in apart when they are on different ports
(`http://host:8080`, `http://host:8081`); 2.8 and older shared one sign-in per host name, so
reach those under different host names (the IP address and the name) or in separate browser
profiles.

- **Windows:** `ser2netweb-windows-x64.exe --install-service --service-name line2`
  (data in `C:\ProgramData\ser2netweb\line2`) (and a firewall rule per service:
  [docs/WINDOWS.md](../WINDOWS.md)).
- **Linux (systemd):** the template `packaging/systemd/ser2netweb@.service` runs one instance per
  name, with its data in `/var/lib/ser2netweb/<name>` and its address in
  `/etc/ser2netweb/<name>.env` (`SER2NETWEB_BIND_IP=0.0.0.0`, `SER2NETWEB_PORT=8081`); the
  instance name is its name in notifications. Install the unit and the bundled
  dependencies once, and the dependencies again after each upgrade (the instances start
  with `--no-bootstrap`, and their start-up log warns while `lib/` is out of date):
  ```bash
  sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo install -d -o ser2netweb -g ser2netweb /opt/ser2netweb/lib
  sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py        # again after each upgrade
  sudo systemctl enable --now ser2netweb@line1 ser2netweb@line2
  ```
  (2.9.x's `ser2net@.service` instances: *Upgrading from 2.9.x* under Run as a service.)
- **Docker:** one container per instance, each with its own volume, `container_name` and
  published ports (`8081:8080`), and `SER2NETWEB_NODE_NAME` (or `hostname:`) for its name
  ([docs/DOCKER.md](../DOCKER.md)).

## Time synchronisation

ser2netweb takes every date from the system clock and never sets it (the systemd unit's
system call filter refuses that). A wrong clock puts wrong times in `all.log`, `audit.log`,
traces and backup names, can make the 15-day log trim and, with a retention period, the
deletion of old logs and backups keep or drop the wrong ones (the newest 50 backups are
chosen by name, which a clock that went back doesn't change), and makes date checks fail: sign-in sessions, two-factor
codes, SSO, and TLS certificates (MQTT, SMTP, webhooks, SSO, and a self-signed certificate
made while the clock was wrong). How long something has been running (uptime, connection
times, the cluster's peer list) is measured with a clock that no clock step changes.

**A clock set while ser2netweb runs** (by hand, by time sync catching up, by a VM host) is
noticed: every 5 seconds the system clock is compared with a clock no step changes, and a
jump of 1 second or more is written to `all.log` with its direction and size, recorded in
the audit log (`clock_step`; at most one line a minute, which says how many more there
were), marked in every running trace with a `!!` line where its times jump, counted in
`/metrics` (`ser2net_clock_steps_total`; `clock_steps` in `/api/v1/status`) and sent as the
optional **System clock stepped** notification. NTP's gradual slewing is not a step, and
neither is a resume from suspend or hibernation: the comparison clock counts the time
asleep (`CLOCK_BOOTTIME` on Linux, `CLOCK_MONOTONIC` on macOS, `GetTickCount64` on
Windows).

- **Linux:** keep `systemd-timesyncd` or `chrony` running, pointed at an NTP server the
  machine can reach; on an offline plant network a local one (a router, a domain
  controller, a GPS time server): `NTP=10.0.0.1` in `/etc/systemd/timesyncd.conf`, or
  `server 10.0.0.1 iburst` in `/etc/chrony/chrony.conf`. `timedatectl` shows whether the
  clock is synchronised.
- **Raspberry Pi and other boards without an RTC** (Pi 3/4; the Pi 5's RTC needs its
  battery): until NTP answers, the clock starts in the past. `fake-hwclock` (installed on
  Raspberry Pi OS) at least brings back the last saved time at boot; an RTC module keeps
  the real one.
- **Windows:** the Windows Time service: `w32tm /config /manualpeerlist:10.0.0.1
  /syncfromflags:manual /update`, then `w32tm /resync`; `w32tm /query /status` shows its
  source. A domain member takes its time from the domain controllers.
- **Docker:** a container uses the host's clock: synchronise the host. (Its time zone is
  separate: `TZ`, see [`docs/DOCKER.md`](../DOCKER.md).)
- **Waiting for the clock at boot:** the systemd unit waits for the network, not for time
  sync, because on a network without an NTP server ser2netweb would then never start. To
  wait anyway, enable `systemd-time-wait-sync.service` and add `After=time-sync.target`
  and `Wants=time-sync.target` with `systemctl edit ser2netweb`.
- **What ser2netweb checks:** the start-up log has a WARNING when the clock reads earlier
  than the newest configuration backup, the last change to `config.json` or the making of
  this version. Settings → *Admin interface* shows the server's time (UTC, and local with
  its zone), the same warning for admins, and a note when this browser's clock and the
  server's differ by more than 2 minutes.

---

**Next:** [Updates](updates.md) · **Related:** [Install & run](install.md) · [Command-line options and environment variables](command-line.md) · [Configuration & state files](configuration.md) · [Windows](../WINDOWS.md) · [Docker](../DOCKER.md)
