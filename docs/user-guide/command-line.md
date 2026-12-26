---
title: "Command-line options and environment variables"
description: "The options ser2netweb takes on its command line (--data-dir, --config, --set-password, …) and the environment variables it reads."
---

**🌐 [Türkçe](../tr/kilavuz/command-line.md) · [English](command-line.md)**

# Command-line options and environment variables

The options ser2netweb takes on the command line and the environment variables it reads.

## Command-line options

`python3 ser2netweb.py [options]`, `ser2netweb-linux-x64 [options]`, `ser2netweb-windows-x64.exe
[options]` (`--help` lists them, and the commands `history verify`, `history export` and
`backup decrypt`, each with its own `--help`). `ser2net.py`, the start script's name up to 2.9.x, still
works and runs the same, so units and scripts that name it need no change:

| Option | What it does |
|---|---|
| `--data-dir DIR` | where `config.json`, its backups, the logs and traces live (default: `data/` next to `ser2netweb.py` or the binary, for Scoop's in its persist folder; `/var/lib/ser2netweb` for the `.deb` / `.rpm` / AUR package's; the data directory of its service for a distribution's package built from the recipes in `packaging/` (`/var/lib/ser2netweb`; FreeBSD `/var/db/ser2netweb`, MacPorts `/opt/local/var/db/ser2netweb`, or the user's data folder while only that has a `config.json`, as an older package left it; `--about` then says `Build: distribution package (<its name>)`, see [docs/maintainers/PACKAGING.md](../maintainers/PACKAGING.md)); the user's data folder for a pip / pipx, winget or Chocolatey install, see [*pipx / pip*](install.md#pipx--pip) and [*Windows package managers*](install.md#windows-package-managers-winget-scoop-chocolatey); `$(brew --prefix)/var/ser2netweb` for Homebrew's, or the user's data folder that 3.0.0 used there, see [*Homebrew*](install.md#homebrew-macos-linux); `/var/snap/ser2netweb/common/data` for the snap's, as root); give ser2netweb a folder of its own |
| `--config FILE` | a `config.json` elsewhere; its folder is the data directory then |
| `--reconfigure` | ask again for the admin UI's address and port on the console, then start |
| `--online` | let the dependency bootstrap fall back to PyPI for a wheel `vendor/wheels/` lacks (source installs) |
| `--no-bootstrap` | skip the dependency bootstrap (the packages are importable already) |
| `--version` | print the version and exit |
| `--about` | print the versions of Python, OpenSSL and the components, and where each is loaded from |
| `--licenses` | print the licence texts of ser2netweb and every bundled component |
| `--healthcheck` | exit 0 when this data directory's running instance answers on `/healthz`, else 1 |
| `--set-password USER` | set a local account's password (making it an admin account if it doesn't exist), sign its sessions out and turn its two-factor sign-in off; also while ser2netweb runs |
| `--sign-out-all` | end every web UI session (a new session key) |
| `--reload` | have the running ser2netweb of this data directory apply `config.json` again (SIGHUP and `systemctl reload` do the same) |
| `--check-update` | look for a newer release now, with the sources of `config.json` (default GitHub), and say how to update this installation; exit 0 up to date, 2 a newer release, 1 a failed or refused check (see [*Updates*](updates.md)) |
| `--make-update-mirror DIR`, `--version X` | fill DIR with the latest release from GitHub (or X), checked against `SHA256SUMS` and GitHub's attestations, for nodes whose update source is that folder (see [*Updates*](updates.md)); `--version` alone prints the version |
| `--update`, `--version X`, `--from DIR`, `--yes` | look for a newer release, download and verify this installation's file and install it, where this kind of installation installs an update by itself (the Windows exe and service, the Linux binary, a pip environment; elsewhere it says so); it asks first unless `--yes`; `--version X`: only that release; `--from DIR`: from a folder instead of `config.json`'s sources; exit 0 installed or up to date, 1 not installed (see [*Updates*](updates.md)) |
| `--install-service`, `--uninstall-service`, `--service-name NAME`, `--allow-unsafe-location` | the Windows service ([`docs/WINDOWS.md`](../WINDOWS.md)) |

`--set-password`, `--sign-out-all`, `--reload`, `--about`, `--licenses`, `--version`,
`--healthcheck`, `--check-update`, `--make-update-mirror` and `--update` do their work and
exit; the others start ser2netweb.

## Environment variables

What a container, a service unit or a script sets for a run (each is explained with its
feature):

| Variable | What it sets |
|---|---|
| `SER2NETWEB_BIND_IP`, `SER2NETWEB_PORT` | the admin UI's address and port, which win over `config.json` at every start (`*`: every interface, IPv4 and IPv6); each works on its own: the port alone keeps `config.json`'s bind IP (3.0.0 ignored a port set without a bind IP) |
| `SER2NETWEB_ADMIN_PASSWORD_FILE`, `SER2NETWEB_ADMIN_USER` | the first admin account, from a file (a Docker secret), while there is no account |
| `SER2NETWEB_NODE_NAME` | this instance's name |
| `SER2NETWEB_PUBLIC_URL`, `SER2NETWEB_TRUSTED_PROXIES` | what Settings → Reverse proxy sets |
| `SER2NETWEB_LOG_STDOUT=off` | the log lines in `all.log` only |
| `SER2NETWEB_LOW_PORTS=1` | Docker: ports below 1024 on the host network |
| `SER2NETWEB_LOOP_WATCHDOG` | the event loop watchdog's limit in seconds (at least 10; `0`: off) |
| `SER2NETWEB_WINDOWS_LOOP=proactor`, `SER2NETWEB_WINDOWS_SERIAL=pyserial` | Windows: the event loop, the serial port class |
| `SER2NETWEB_LIB_OVERRIDE` | a folder whose Python modules load before the bundled ones (ldap3, LGPL) |
| `SER2NETWEB_SOURCE_URL` | the footer's source code link, for a modified copy |
| `SER2NETWEB_ARCHIVE_FOLDERS` | the folders a folder archive destination may use (`:`-separated, on Windows `;`; see [*Archive destinations*](archives.md)) |

Up to 2.9.x their names began with `SER2NET_` (`SER2NET_BIND_IP` and so on). The old names
still work, so compose files, units and scripts that use them need no change; when both
names of a variable are set, the `SER2NETWEB_` one wins, also when it is set to an empty
value.

---

**Next:** [Usage](usage.md) · **Related:** [Install & run](install.md) · [Run as a service](service.md) · [Configuration & state files](configuration.md)
