---
title: "Install on Windows, Linux, macOS, Docker"
description: "Every way to install ser2netweb: standalone binary, winget, Scoop, Chocolatey, .deb/.rpm, APT and DNF repositories, pipx, Homebrew, AUR, Snap, Docker, source."
---

**🌐 [Türkçe](../tr/kilavuz/install.md) · [English](install.md)**

# Install & run

Pick a way from the table below, install ser2netweb and start it; the requirements and each way's details follow. The [command-line options](command-line.md) and [running it as a service](service.md) have pages of their own.

| Way | Runs on | Needs |
|---|---|---|
| [Standalone binary](#standalone-binary-nothing-else-to-install) | Windows x64; Linux x86_64 and arm64 with glibc ≥ 2.28 (Raspberry Pi 3/4/5 with a 64-bit OS) | nothing |
| [winget](#windows-package-managers-winget-scoop-chocolatey) (`winget install haliskilic.ser2netweb`) | Windows 10/11, Windows Server 2016 or newer (x64) | winget; data in `%LOCALAPPDATA%\ser2netweb` |
| [Scoop](#windows-package-managers-winget-scoop-chocolatey) (bucket `haliskilic/scoop-bucket`) | Windows 10/11, Windows Server 2016 or newer (x64) | Scoop; data in `~\scoop\persist\ser2netweb\data` |
| [Chocolatey](#windows-package-managers-winget-scoop-chocolatey) (`choco install ser2netweb`) | Windows 10/11, Windows Server 2016 or newer (x64) | Chocolatey; data in `%LOCALAPPDATA%\ser2netweb` |
| [`.deb` / `.rpm` package](#linux-packages-deb--rpm) (apt / dnf) | Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS; Fedora, RHEL / AlmaLinux / Rocky 8+ (x86_64, arm64) | nothing; data in `/var/lib/ser2netweb` |
| [APT repository](#package-repositories-apt-dnf-zypper) | Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS (amd64, arm64) | nothing; updates come with `apt upgrade` |
| [DNF / YUM repository](#package-repositories-apt-dnf-zypper) (zypper too) | Fedora, RHEL / AlmaLinux / Rocky 8+, openSUSE Leap 15.6+ (x86_64, aarch64) | nothing; updates come with `dnf upgrade` / `zypper update` |
| [Docker](#docker) (GHCR, Docker Hub) | Linux hosts: amd64, arm64, arm/v7 (32-bit Raspberry Pi OS) | Docker |
| [pipx / pip](#pipx--pip) (PyPI) | any OS and CPU | Python 3.10+, pipx; data in the user's data folder |
| [Homebrew](#homebrew-macos-linux) (`brew install haliskilic/tap/ser2netweb`) | macOS (Apple silicon, Intel), Linux | Homebrew; data in `$(brew --prefix)/var/ser2netweb` |
| [AUR](#arch-linux-aur) (`ser2netweb-bin`) | Arch Linux, Manjaro, EndeavourOS (x86_64, aarch64) | an AUR helper or `makepkg`; data in `/var/lib/ser2netweb` |
| [Snap](#snap) (`snap install ser2netweb`) | Linux with snapd (amd64, arm64): USB serial adapters only | snapd; data in `/var/snap/ser2netweb/common/data` |
| From source (below) | any OS and CPU: also macOS, 32-bit ARM, Windows on ARM | Python 3.10+ with pip; offline from the bundled wheels |

```bash
# Linux / macOS / Raspberry Pi (any CPU)
python3 ser2netweb.py            # or: ./start.sh

# Windows
start.bat
```

## Requirements

- **Python 3.10+** installed, with pip (Debian / Ubuntu / Raspberry Pi OS ship it apart:
  `sudo apt install python3-pip`). Nothing else — dependencies ship in `vendor/wheels/` and
  install to `./lib` on first run (offline), on any OS and CPU. An older `python3` (RHEL /
  AlmaLinux / Rocky 8 and 9) is refused with a message: install a newer one
  (`sudo dnf install python3.11`; `./start.sh` picks it up) or use the standalone binary.
  CI tests 3.10–3.15; a Python past its end of life (3.10) stays supported until a
  dependency pinned for it has a known vulnerability no release for it fixes, announced
  one minor release ahead ([CONTRIBUTING → Python versions](../../CONTRIBUTING.md#python-versions)).
- Linux: membership in the serial devices' group to **open** serial ports (listing ports
  needs no privilege). It is `dialout` on Debian, Ubuntu, Raspberry Pi OS, Fedora, RHEL and
  openSUSE, but `uucp` on Arch, Manjaro and EndeavourOS (which have no `dialout` group); a
  device says which: `stat -L -c %G /dev/ttyUSB0`.
  ```bash
  sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"   # then log out/in
  ```
  A port that won't open, a device that disappears, a Raspberry Pi UART:
  [`docs/LINUX-SERIAL.md`](../LINUX-SERIAL.md).
- Windows: no extra privileges for COM ports.
- Optional: `cryptography` (`requirements/optional.txt`) to generate a self-signed admin
  certificate, else the `openssl` command is used if there is one.

## Standalone binary (nothing else to install)

Every release attaches a Windows `.exe` and a Linux binary to **GitHub Releases**. Each
is one file with everything inside — Python, OpenSSL, the VC++ runtime (Windows), MQTT /
LDAP / OIDC support — so no Python, `openssl` or other package is needed. Download and
run; config/logs are written to `data/` next to the binary.

| File | Runs on |
|---|---|
| `ser2netweb-windows-x64.exe` | Windows 10/11, Windows Server 2016 or newer (x64) |
| `ser2netweb-linux-x64` | x86_64 Linux with glibc ≥ 2.28: RHEL / AlmaLinux / Rocky 8+, Debian 11+, Ubuntu 20.04+, Fedora, openSUSE Leap 15 (not musl/Alpine — use Docker there) |
| `ser2netweb-linux-arm64` | 64-bit ARM Linux with glibc ≥ 2.28: Raspberry Pi 3/4/5 (64-bit Raspberry Pi OS 11+ or Ubuntu), ARM industrial gateways, AWS Graviton, the same distributions |

Up to 2.9.x these files were called `ser2net-*` (`ser2net-linux-x64`, …); from 3.0.0 on a
release has them under the `ser2netweb-*` names only, so a download script that names the
old ones needs the new names.

Other platforms — 32-bit ARM (32-bit Raspberry Pi OS, armv7 gateways), macOS, Windows on ARM:
run from source (`python3 ser2netweb.py`), which works offline there too (see *Offline install*),
or on 32-bit ARM the Docker image (arm/v7).
Windows 11 on ARM also runs the x64 exe (emulated).

Every release also publishes `SHA256SUMS`, a CycloneDX SBOM per binary (`*.cdx.json`), the
license texts, `ser2netweb-standalone.service`, the systemd unit for the Linux binaries,
`ser2netweb-install.sh`, which installs a binary with it (see [*Run as a service*](service.md)), the
Linux binaries as `.deb` / `.rpm` packages (see *Linux packages*), the PyPI package's wheel
and sdist, and `update-manifest.json`, which the update check reads (see [*Updates*](updates.md)); the
binaries, the packages and the manifest carry GitHub build provenance:
`sha256sum -c SHA256SUMS --ignore-missing`,
`gh attestation verify ser2netweb-linux-x64 -R haliskilic/ser2netweb`. The Windows exe is **not
code-signed yet** (it will be once a signing service is configured —
[`docs/maintainers/SIGNING.md`](../maintainers/SIGNING.md)), so SmartScreen may warn on first run; verify it on
Windows with `Get-FileHash` against `SHA256SUMS` and `gh attestation verify`, then *More
info → Run anyway* ([`docs/WINDOWS.md`](../WINDOWS.md)).

Every pull request and release proves it (`tests/packaging/test_standalone.py`): the bundle may
need nothing but OS-base libraries (glibc ≤ 2.28 / Windows system DLLs; Linux on x86_64
and arm64), the binary must
work with an empty `PATH` (no Python, no `openssl`), and the Linux one must run in clean
AlmaLinux 8/9, Debian 11/12, Ubuntu 20.04/22.04/24.04/26.04, openSUSE Leap 15.6 and Fedora
containers, including a serial port at a rate without a termios constant (250000 baud).

Linux notes: `chmod +x ser2netweb-linux-x64`; serial ports need the devices' group
(`dialout`; `uucp` on Arch, see Requirements). The binary unpacks itself to `$TMPDIR`
(default `/tmp`) on start — if `/tmp` is mounted `noexec`, point `TMPDIR` at a directory
that isn't (`ser2netweb-install.sh` does that for the service). While it runs it keeps that
copy locked and its access times fresh, so tmp cleaners (systemd-tmpfiles, tmpreaper)
don't delete it under a long-running instance; a copy left behind by a killed process
still ages out as usual. For certificate checks (MQTT over TLS, OIDC, LDAPS / StartTLS,
HTTPS webhooks, SMTP over TLS) it uses the distribution's CA bundle, or `SSL_CERT_FILE` /
`SSL_CERT_DIR` if set (unless a CA file is set for the MQTT mapping or for LDAP).

`ser2netweb --about` shows the versions (Python, OpenSSL, components) and where each
component is loaded from, with the known folders shortened (`<python>`, `<ser2netweb>`,
`<bundle>`, `<override>`, `~`) so the account name in a path stays out — add it to bug
reports, and mask IP addresses, user names and the host name in log lines you paste.
`ser2netweb --licenses` prints the license text of every component inside the
executable (releases also attach it as `*.THIRD-PARTY-LICENSES.txt`).

Build it yourself — Windows: `pwsh tools\build\build_standalone_windows.ps1` (what the release
runs: the pinned python-build-standalone interpreter, the hash-locked packages, license
texts and SBOM), or with a Python 3.12 of your own
`pip install --require-hashes --only-binary=:all: -r requirements/lock.txt -r requirements/build.txt && pyinstaller packaging/pyinstaller/ser2netweb.spec`
(the spec then writes the `--licenses` text itself, from that environment);
Linux (in an old-glibc container, so the result runs on older distributions too):
`docker run --rm -v "$PWD:/src" -w /src almalinux:8 bash tools/build/build_standalone_linux.sh`.

On first run:
1. The **console** asks which local IP the admin UI binds to (machine IPs, every
   interface for IPv4, IPv6 or both, or custom) and a port (default 8080). Enter keeps
   the address it has: the safe **127.0.0.1** on a first run, which is also the
   headless/service default.
2. Open the printed URL; **set the admin password** on the first screen. Open it by the
   machine's IP address or `localhost`: reached through another host name (a reverse
   proxy, the Docker host's name) the setup page also asks for the one-time code in
   `data/setup-code.txt`, so that no other web page can claim a new install (DNS
   rebinding). No browser at hand: `ser2netweb --set-password admin` (see [Security](security.md)).
3. From the dashboard, **Add mapping**: pick a COM/tty and map it to an IP:port.

Change the bind IP later:
```bash
python3 ser2netweb.py --reconfigure
```

## Windows package managers (winget, Scoop, Chocolatey)

The same `ser2netweb-windows-x64.exe` of each release (checked against its SHA-256), put on
`PATH` as `ser2netweb` and kept up to date by the package manager:
```powershell
winget install haliskilic.ser2netweb        # later: winget upgrade haliskilic.ser2netweb
scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket
scoop install haliskilic/ser2netweb         # later: scoop update ser2netweb
choco install ser2netweb                    # (elevated) later: choco upgrade ser2netweb
```
The package manager owns the program's folder, so ser2netweb keeps its data out of it
(`ser2netweb --about` names the package manager, `ser2netweb --help` the data folder;
`--data-dir` chooses another):

| | Data (`config.json`, backups, logs) |
|---|---|
| winget | `%LOCALAPPDATA%\ser2netweb` (3.0.0: `data\` in winget's package folder, which upgrades keep and later versions go on using) |
| Scoop | `~\scoop\persist\ser2netweb\data`, the folder Scoop keeps across updates (`scoop uninstall --purge ser2netweb` deletes it) |
| Chocolatey | `%LOCALAPPDATA%\ser2netweb` (from the first release that recognises Chocolatey's folder; 3.0.0 isn't pushed there) |

As a service: `ser2netweb --install-service` from an elevated prompt copies the exe to
`C:\Program Files\ser2netweb\` (data in `C:\ProgramData\ser2netweb\`), as with the
downloaded exe, so the package manager's upgrades don't reach the service: after one, run
`ser2netweb --install-service` again; before removing the package,
`ser2netweb --uninstall-service` ([`docs/WINDOWS.md`](../WINDOWS.md#winget-scoop-and-chocolatey)).

## Linux packages (.deb / .rpm)

Every release also has the Linux binary as a package, for x86_64 and arm64:
`ser2netweb_X.Y.Z_amd64.deb` / `ser2netweb_X.Y.Z_arm64.deb` (Debian 11+, Ubuntu 20.04+, 64-bit
Raspberry Pi OS) and `ser2netweb-X.Y.Z-1.x86_64.rpm` / `ser2netweb-X.Y.Z-1.aarch64.rpm`
(Fedora, RHEL / AlmaLinux / Rocky 8+), X.Y.Z being the release's version. Download it (and
`SHA256SUMS` to check it), then:
```bash
sudo apt install ./ser2netweb_X.Y.Z_amd64.deb      # Debian, Ubuntu, Raspberry Pi OS
sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm   # Fedora, RHEL, AlmaLinux, Rocky
sudo systemctl enable --now ser2netweb             # installing it doesn't start it
```
It installs the binary as `/usr/bin/ser2netweb`, its unit as
`/usr/lib/systemd/system/ser2netweb.service` (`ser2netweb-standalone.service` with that path:
the same sandbox), the account `ser2netweb` and its data directory `/var/lib/ser2netweb`
(0700), and the licence texts and the documentation in English and in Turkish (this guide,
the use cases, the topic guides) in `/usr/share/doc/ser2netweb`, laid out as in `docs/` so
that the links between the pages work offline: `user-guide/`, `use-cases/`, `maintainers/` and the topic guides,
the Turkish ones in `tr/` (without the screenshots). Installing it neither enables nor starts the service;
`sudo systemctl enable --now ser2netweb` does, and the web UI then
listens on `127.0.0.1:8080` (for the network: `sudo systemctl edit ser2netweb`, see *Run as
a service*). It also installs `ser2netweb-helper.service`, the optional root helper that sets
the bit rate and modes of the CAN interfaces `/etc/ser2netweb/helper.json` names, off as well
(`sudo systemctl enable --now ser2netweb-helper`; examples of that file and of
systemd-networkd's CAN settings in `/usr/share/doc/ser2netweb/examples`).
Without `--data-dir` the packaged `ser2netweb` works on that data directory:
`sudo -u ser2netweb ser2netweb --set-password admin` sets the first password. A newer
package (`apt install` / `dnf install` of its file) restarts a running service; removing it
(`sudo apt remove ser2netweb`, `sudo dnf remove ser2netweb`) stops and disables the service
and keeps `/var/lib/ser2netweb` and the account (delete them by hand). It is unrelated to the
classic ser2net daemon's `ser2net` package: both can be installed.
Where `/tmp` is mounted `noexec`, the package has both services unpack the binary in
`/var/cache/ser2netweb` and `/var/cache/ser2netweb-helper` instead (a drop-in, `tmpdir.conf`,
which a removal takes away). `/tmp` made `noexec` later: install the same package again
(`apt install --reinstall`, `dnf reinstall`). A command run by hand needs such a folder too, once the service has made it:
`sudo -u ser2netweb env TMPDIR=/var/cache/ser2netweb ser2netweb --set-password admin`.
`gh attestation verify ser2netweb_X.Y.Z_amd64.deb -R haliskilic/ser2netweb` checks where it
was built. The package doesn't move a 2.9.x install (`ser2net.service`, `/var/lib/ser2net`): `ser2netweb-install.sh`
does ([*Upgrading from 2.9.x*](service.md#upgrading-from-29x) under *Run as a service*). A binary installed by
`ser2netweb-install.sh` has its unit in `/etc/systemd/system`, which hides the package's:
switch with `sudo sh ser2netweb-install.sh --uninstall` (the data stays), then the package.

## Package repositories (apt, dnf, zypper)

The same packages also come from signed repositories on GitHub Pages
([the repositories' page](https://haliskilic.github.io/ser2netweb/packages/)), so the package manager keeps them updated (the
newest three releases, x86_64 and arm64; [docs/PACKAGES.md](../PACKAGES.md) has updating,
removing and how they are checked):
```bash
# Debian, Ubuntu, Raspberry Pi OS (64-bit)
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update
sudo apt install ser2netweb
# Fedora, RHEL, AlmaLinux, Rocky
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb
# openSUSE
sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc
sudo zypper addrepo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo zypper refresh
sudo zypper install ser2netweb
sudo systemctl enable --now ser2netweb             # installing it doesn't start it
```
They are signed with the key `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799` (RSA
4096, until 2031-11-12; `ser2netweb-archive-keyring.asc` / `.gpg` on the site and
[`packaging/linux/ser2netweb-archive-keyring.asc`](../../packaging/linux/ser2netweb-archive-keyring.asc)):
dnf shows it on the first install, accept it only with this fingerprint. The `.rpm` files
in the repository are signed with it too, and dnf and zypper check both: the repository
metadata, which holds the SHA-256 of every package, and each package's own signature
(`repo_gpgcheck=1`; `gpgcheck=1` for dnf, `pkg_gpgcheck=1` for zypper, which otherwise
skips a package's signature once the metadata's is good). A `ser2netweb.repo` fetched while
the packages weren't signed yet says `gpgcheck=0` and keeps working (the metadata is still
checked); fetching it again (for zypper: removing the repository and adding it again) turns
the package check on. The release's `.rpm` assets on GitHub are the unsigned build of the
same packages (`SHA256SUMS`, `gh attestation verify`); [docs/PACKAGES.md](../PACKAGES.md)
has the details.

## pipx / pip

The PyPI package `ser2netweb`, for any OS and CPU with Python 3.10 or newer:
```bash
pipx install ser2netweb             # or "ser2netweb[all]": also MQTT, LDAP, OIDC, certificates
ser2netweb                          # the first run asks for the web UI's address
pipx upgrade ser2netweb
```
pip installs the dependencies from PyPI (ranges around the pins of `requirements.txt`), so it
needs the network or an index mirror; the wheels in `vendor/wheels` are for the source
checkout. The extras `mqtt` (paho-mqtt), `ldap` (ldap3), `oidc` (authlib), `tls`
(cryptography: self-signed certificates in-process), `can` (python-can: CAN adapters without
a Linux driver), `dbc` (cantools: ARXML, KCD and SYM databases; DBC files need nothing),
`sftp` (asyncssh) and `smb` (smbprotocol), for the traffic history's [archive
destinations](archives.md) over SFTP and on a Windows or Samba share, and `all` add the
optional packages (later: `pipx inject ser2netweb paho-mqtt`). A pip /
pipx install keeps its data in the user's data folder, never next to the package:

| OS | Data folder |
|---|---|
| Linux and other Unix | `$XDG_DATA_HOME/ser2netweb`, else `~/.local/share/ser2netweb` |
| macOS | `~/Library/Application Support/ser2netweb` |
| Windows | `%LOCALAPPDATA%\ser2netweb` |

`--data-dir` (or `--config`) chooses another; `ser2netweb --help` names this one and
`ser2netweb --about` says `Build: Python package (pip / pipx)`. `python -m ser2netweb` runs
the same. For a service take the binary, the packages or Docker: a pip install isn't a
Windows service (`--install-service` refuses), and it has no systemd unit of its own.

## Homebrew (macOS, Linux)

The tap `haliskilic/tap` has a formula that builds ser2netweb from the release's source into
a virtual environment of Homebrew's Python 3.15, with MQTT, LDAP, OIDC, SFTP (`asyncssh`),
SMB (`smbprotocol`) and `cryptography` (from Homebrew's own formula); `bcrypt` (passphrase-protected
OpenSSH keys for SFTP: needs Rust and build-time crates.io access to build from source) and
the CAN extras (`python-can`, `cantools`) are left out (passwords, unencrypted OpenSSH keys
and PEM/PKCS#8 keys work with SFTP):
```bash
brew trust haliskilic/tap                 # once: Homebrew loads another tap's formulae once trusted
brew install haliskilic/tap/ser2netweb
brew services start ser2netweb            # the web UI on 127.0.0.1:8080, also after a restart
ser2netweb --data-dir "$(brew --prefix)/var/ser2netweb" --set-password admin
```
The service runs as you (a launchd agent on macOS, a systemd user unit on Linux) with its
data, `all.log` too, in `$(brew --prefix)/var/ser2netweb`; `brew services info ser2netweb`
shows it. After `brew upgrade ser2netweb`: `brew services restart ser2netweb`;
`brew uninstall ser2netweb` keeps the data folder. `--data-dir` as above works with every
version; after 3.0.0 that folder is also the default of a Homebrew install, and
`ser2netweb --about` says `Build: Homebrew formula`. 3.0.0 without `--data-dir` kept its data
in the user's data folder (as a pip install does): while that folder has a `config.json` and
`$(brew --prefix)/var/ser2netweb` has none, later versions go on using it. Serial ports: `/dev/cu.usbserial-*` /
`/dev/cu.usbmodem*` on macOS; on Linux your account needs the ports' group (`dialout`, `uucp`
on Arch). The tap proposes each new release's formula within a day (its workflow "bump");
`packaging/homebrew/make_formula.py` makes it.

## Arch Linux (AUR)

The AUR package `ser2netweb-bin` is the release's binary for x86_64 and aarch64, installed
as the `.deb` installs it:
```bash
yay -S ser2netweb-bin                     # or paru, or by hand:
# git clone https://aur.archlinux.org/ser2netweb-bin.git && cd ser2netweb-bin && makepkg -si
sudo systemctl enable --now ser2netweb    # installing it doesn't start it
sudo -u ser2netweb ser2netweb --set-password admin
```
It installs `/usr/bin/ser2netweb`, the unit `/usr/lib/systemd/system/ser2netweb.service`
(`ser2netweb-standalone.service` with that path and `SupplementaryGroups=uucp`, Arch's serial
group), the account `ser2netweb` and `/var/lib/ser2netweb` (sysusers.d / tmpfiles.d, as the
`.deb`) and the licence texts in `/usr/share/licenses/ser2netweb-bin`. An upgrade doesn't
restart a running service (`sudo systemctl try-restart ser2netweb`); removing the package
keeps the data and the account. It is unrelated to the classic daemon's `ser2net` package:
both can be installed. Every release updates it (`.github/workflows/aur.yml`, which builds and
installs it in an Arch container first); `packaging/aur/make_pkgbuild.py` makes the
`PKGBUILD`.

## Snap

The snap `ser2netweb` (strict confinement; amd64, arm64) is the release's binary with a
service that is off until you enable it:
```bash
sudo snap install ser2netweb
sudo snap connect ser2netweb:raw-usb            # USB serial adapters (not connected by itself)
sudo snap connect ser2netweb:hardware-observe   # the port list's details (optional)
sudo snap connect ser2netweb:can-bus            # CAN buses: SocketCAN adapters (can0 ...)
sudo snap start --enable ser2netweb.daemon      # the web UI on 127.0.0.1:8080
sudo ser2netweb --data-dir /var/snap/ser2netweb/common/data --set-password admin
sudo snap set ser2netweb bind-ip=0.0.0.0 port=8080   # the web UI on the network (use TLS there)
```
A strictly confined snap opens a serial device only through an interface. `raw-usb`, which
snapd itself provides on every Ubuntu and which you connect by hand, allows `/dev/ttyUSB*`
and `/dev/ttyACM*`: USB serial adapters, also by their `/dev/serial/by-id` names.
`serial-port` needs a slot that a gadget snap (Ubuntu Core) or snapd's experimental hotplug
provides. Built-in UARTs (`/dev/ttyS*`, a Raspberry Pi's `/dev/ttyAMA0` / `serial0`) can't
be reached from the snap on a regular Ubuntu: use the `.deb`, the binary or Docker for them.
A CAN bus on a SocketCAN adapter (`can0` ...) needs the `can-bus` interface, which is not
connected by itself either (`sudo snap connect ser2netweb:can-bus`). The snap can't change an
interface's bit rate (the root helper, `ser2netweb-helper.service`, isn't part of it): set it
on the host, with systemd-networkd (`packaging/can/80-can.network`) or `ip link`.
The service runs as root inside the confinement (as snap services do), with its data in
`/var/snap/ser2netweb/common/data`, which `sudo snap remove --purge ser2netweb` deletes;
`sudo snap logs ser2netweb.daemon` shows its log. `snap set ser2netweb port=8090` alone is
that port on `127.0.0.1`; `snap unset ser2netweb bind-ip port` goes back to `config.json`'s
address. A snap with classic confinement (no sandbox) would need a
Snap Store review the maintainer asks for; there is none.

## Offline install (no-internet machine)

Dependencies live in `vendor/wheels/`; `ser2netweb.py` installs them to `./lib` on first
launch (`pip install --no-index`). No internet needed. The set covers Python 3.10–3.15 on
every OS and CPU: everything but psutil is pure Python, and psutil (the network interface
list) is bundled for Linux x86_64 and Windows x64. Elsewhere — ARM Linux (32- and 64-bit
Raspberry Pi OS), macOS, Alpine/musl, Windows on ARM or a 32-bit Windows Python — the first
launch installs the set without it and says so; the interface lists then come from Python's
standard library, which may miss an interface (`--about` shows `psutil not installed`;
`python3 bootstrap.py --online` adds it from PyPI where it has a wheel for the machine or a
C compiler is there). CI runs this offline first start on Linux x86_64 and arm64, Windows,
macOS and 32-bit ARM (armv7, emulated). After a `requirements.txt` change, refresh the set with
`python3 tools/release/refresh_wheels.py` (`tests/packaging/test_vendor_wheels.py` checks it). Each wheel's
sha256 is in `vendor/wheels/SHA256SUMS`, and the first launch refuses to install from a set
where a listed wheel differs (CI compares every wheel with the file PyPI publishes); wheels
you add yourself aren't listed and install as they are.
To enable the optional features (MQTT/LDAP/OIDC) on an offline source install, download
their wheels too: `python3 -m pip download -r requirements/optional.txt -d vendor/wheels`,
then, in ser2netweb's folder and as the account it runs as, `python3 -m pip install
--target lib --no-index --find-links vendor/wheels -r requirements/optional.txt` (online:
without `--no-index --find-links vendor/wheels`; into `lib/`, as a Python the distribution
manages takes no packages). (The standalone binary already bundles them.)

## Upgrading a source install

Update the files (`git pull`, or unpack the new source over the old one) and restart
ser2netweb. When the new version pins other dependency versions, its first start installs
them into `lib/`, offline and once (a few seconds); packages you added to `lib/` stay, and
the old versions' metadata is removed. `lib/.ser2net-deps.json` records what `lib/` was
installed for (the pins, the Python version, the platform), so a new Python is handled the
same way. Upgrading from 2.8.x or older, this first start replaces what those versions left
in `lib/` (possibly 2.7's starlette and anyio, which have published advisories).
When that can't be done — no pip for that Python, `lib/` not writable for the account
ser2netweb runs as, or another ser2netweb still running from the same folder — ser2netweb starts
with the old `lib/` and
says why in its log (`WARNING: … ./lib …`). It also starts on an out-of-date `lib/` (2.7's
packages included) and only warns; as those old packages have published advisories, run
`python3 bootstrap.py` after the upgrade.
`python3 bootstrap.py` installs the set by hand (stop ser2netweb first, and run it as the
account ser2netweb runs as, e.g. `sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py`); with
`--no-bootstrap` that is the way after every upgrade, and the start-up log warns while
`lib/` is out of date. The one-off commands (`--set-password`, `--sign-out-all`, `--reload`,
`--about`, `--install-service`), which may run beside a running ser2netweb, leave `lib/` as it is and
only warn.

## Docker

```bash
docker compose up -d        # edit `devices:` and `ports:` in docker-compose.yml first
```
Without compose, use the `docker run` command in
[`docs/DOCKER.md`](../DOCKER.md#plain-docker-run) (the published image,
`--restart unless-stopped`, `--init`, the mapping ports, a `/dev/serial/by-id` device, log
limits).
Published image (every release; amd64, arm64, and arm/v7 for 32-bit ARM such as 32-bit
Raspberry Pi OS): `docker pull ghcr.io/haliskilic/ser2netweb:latest`
(or `:X.Y`, `:X.Y.Z`); `docker-compose.yml` uses it. Up to 2.9.x the image was
`ghcr.io/haliskilic/ser2net`: that image no longer exists (since 2026-11-13 a pull of it
fails, and the 2.x images are no longer on GHCR), so change the image to
`ghcr.io/haliskilic/ser2netweb`;
moving a 2.9.x container or compose file over: [`docs/DOCKER.md`](../DOCKER.md#upgrading-from-29x).
The same image, by digest and with the same tags, is on Docker Hub as
`docker.io/haliskilic/ser2netweb` (`docker pull haliskilic/ser2netweb:latest`). Between releases `:latest` and `:X.Y`
are rebuilt on a newer Debian/Python base when it changes (weekly check; `:X.Y.Z` stays as
released) — see [`docs/DOCKER.md`](../DOCKER.md).
Inside the container the UI binds to `0.0.0.0` (set via `SER2NETWEB_BIND_IP` /
`SER2NETWEB_PORT` — the interactive picker can't run headless; `SER2NETWEB_BIND_IP=*` is every
interface, IPv4 and IPv6). Publish each mapping's port
too (a new mapping gets 4001), or use the host network. A serial device's group is taken
from the device itself, so `--group-add` isn't needed for the usual device names. The
process never runs as root: as the `ser2netweb` user (uid 10001), or as the owner of a
bind-mounted `/data` folder (or the `--user` given); a `/data` volume written by an older (root-running)
image is taken over on the first start, and in a bind-mounted folder the files an older
image wrote as root are handed to the folder's owner, so upgrading needs no manual step
(but on the host network with a mapping port below 1024: `SER2NETWEB_LOW_PORTS=1`, see
[`docs/DOCKER.md`](../DOCKER.md#ports-and-networking)).
The image has a `HEALTHCHECK` (`ser2netweb --healthcheck`). Behind a reverse proxy,
`SER2NETWEB_PUBLIC_URL` and `SER2NETWEB_TRUSTED_PROXIES` set what Settings → Reverse proxy does
([`docs/REVERSE-PROXY.md`](../REVERSE-PROXY.md)). Details:
[`docs/DOCKER.md`](../DOCKER.md).

## Moving from the classic ser2net

Coming from the classic `ser2net` daemon (the distribution package)? Import its
`/etc/ser2net/ser2net.yaml` or `/etc/ser2net.conf` in **Settings → Mappings export /
import**: the preview shows each connection as the mapping it becomes, which come in
disabled and why, and what works differently. Before you apply it (that starts the enabled
mappings):
- stop and disable the classic daemon (`sudo systemctl disable --now ser2net`), which holds
  the same ports and devices (its unit is `ser2net.service`, ser2netweb's
  `ser2netweb.service`: both can stay installed);
- give the service `CAP_NET_BIND_SERVICE` for ports below 1024, or move them up (the classic
  daemon usually ran as root; [*Ports below 1024*](service.md#ports-below-1024) under Run as a service);
- check the TLS / client certificate rows and the ones that came in disabled.

A mapping keeps its serial device open, so an open string goes out once when the port opens
(not for each client) and other programs can't use the device between sessions; tick **Open
the serial port only while a client is connected** on a TCP server mapping for what the
classic ser2net did. The steps,
what differs and an option table: [`docs/MIGRATING-FROM-SER2NET.md`](../MIGRATING-FROM-SER2NET.md).

---

**Next:** [Command-line options and environment variables](command-line.md) · **Related:** [Run as a service](service.md) · [Docker](../DOCKER.md) · [Windows](../WINDOWS.md) · [Linux package repositories](../PACKAGES.md) · [Moving from ser2net](../MIGRATING-FROM-SER2NET.md)
