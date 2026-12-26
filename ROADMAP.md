# ser2netweb — Roadmap

> Current release: **v3.14.0**. CI is green across Linux + Windows × Python 3.10–3.15.

## Shipped

> Milestone labels vs. tags: v1.0–v2.0 are their tags; v2.1a is `v2.1`; v2.1b, v2.2 and v2.3
> shipped together as `v2.3.0` (the `v2.2` tag is Python 3.10 support and the offline
> bundle); v2.4 is `v2.4.0`; v2.6 is `v2.6.0` plus `v2.6.1` (remote edit); later labels
> match their `vX.Y.Z` tags.

### v1.0 — MVP
- Serial↔TCP server bridge: raw / telnet / rfc2217
- Full serial config; live (polled) port list; machine-IP bind picker
- Many-mapping CRUD web UI (Jinja2 + HTMX); atomic JSON config
- Password + CSRF + sessions; allowed + high-priority client IP/CIDR access control
- Per-mapping logs with 100 MB / 15-day retention; offline wheel install

### v1.1 — hardening & ops
- config_lock released before supervisor calls; status snapshot reads
- Session revocation on password change (`pwd_version`); IPv4-mapped IPv6 normalization
- Tight CSP (no `unsafe-inline`; inline *styles* are allowed again since the `v2.2` tag for
  the console, see v2.1a: `style-src 'self' 'unsafe-inline'`, scripts stay `'self'`); data/logs dirs `0700`; expanded systemd hardening
- `closeon`; narrowed serial_io exceptions

### v1.2 — scale & perf
- Per-mapping `client_queue_max`; serial read tuning (limit + `_max_read_size`)
- Telnet negotiation buffer guard; Windows fd-limit docs
- Verified 24 bridges full-duplex byte-exact (`tests/serial/test_fullduplex.py`)

### v2.0 — transports, observability, ops
- **Transports:** TCP client (connect-out), UDP, serial↔serial bridge
- **Per-mapping TLS** for TCP data bridges (server/client)
- **Observability:** per-mapping traffic trace (hex/timestamp), Prometheus `/metrics`,
  config-change audit log
- **Event-driven hotplug** (pyudev / WM_DEVICECHANGE) with polling fallback
- **Admin TLS** via cert/key paths or `openssl` self-signed generation
- **Mappings export/import** (JSON; no accounts or session key, but each mapping's MQTT
  broker password, so treat the file as sensitive) + duplicate

### v2.1a — in-browser serial console
- xterm.js terminal over an authenticated WebSocket (`/api/mappings/{id}/console`):
  read live traffic, or type to the device (net mappings, not read-only)
- Per-mapping monitor sink in the engine; session-cookie auth + Origin/Host CSWSH guard
- CSP `style-src` allows `'unsafe-inline'` (since the `v2.2` tag): xterm.js's DOM renderer adds `<style>`
  elements and style attributes without a nonce (xtermjs/xterm.js#4445); scripts stay
  `'self'` only

### v2.1b — hardening, REST API, Docker & CI
- **Security/correctness fixes:** UDP `allowed_client_ips` enforcement; read-only
  blocks RFC2217 control commands; `stop()`/`start()` lifecycle fixes (3.12+ deadlock,
  serial-task leak); Windows config/log dir lockdown (`icacls`); HTMX validation-error
  visibility; edit no longer drops `match`/RS-485/open-close strings; TCP+UDP same-port
  allowed; cross-mapping serial-device collision check; `start.bat`/systemd fixes
- **Reliability/perf:** scrypt/config-save/log-read moved off the event loop;
  `all.log`/`audit.log` rotation; per-mapping log tail reads
- **REST API** (`/api/v1`): mapping CRUD + start/stop/restart + status + ports,
  bearer-token auth, OpenAPI 3.0 spec
- **Docker** image + `docker-compose` + headless bind env; **CI** (GitHub Actions:
  ruff + ubuntu/windows × Python 3.10–3.13); unified cross-platform test runner

### v2.2 — Modbus, RBAC, LDAP, MQTT (Phase 2)
- **Modbus RTU↔TCP gateway** (`protocol=modbus`): multi-master, bus-locked
  transactions, txn-id integrity, `0x0B` timeout; reply-unit validation. **Edge mode:**
  periodic register polling (uint/int/float 16/32, scaling) published to MQTT
- **Multi-user / RBAC**: `admin` / `operator` / `viewer` roles, server-side enforcement,
  Users panel; legacy single-password config auto-migrates to one admin
- **LDAP / Active Directory auth** (optional `ldap3`): direct or search+bind, LDAP
  group→role mapping, shadow accounts on the RBAC model
- **MQTT publishing** (optional `paho-mqtt`): per-mapping serial-line → broker with
  retained birth/death
- **Client-side virtual COM** recipes (`docs/VIRTUAL-COM.md`)

### v2.3 — UX & access polish
- **OIDC single sign-on** (authorization-code flow + issuer discovery; claim→role
  mapping, shadow accounts) — `ser2netweb/web/oidc_auth.py`, optional `authlib`
- **REST API token roles** (`admin` / `operator` / `viewer`; `viewer` is read-only)
- **Light / dark theme toggle** (persisted in `localStorage`); xterm fit-to-window addon
- _(i18n was dropped — the UI stays English by decision.)_

### v2.4 — packaging & distribution
- **PyInstaller standalone builds** (Windows `.exe`, Linux binary) bundling the optional
  MQTT/LDAP/OIDC deps; GitHub Actions release artifacts published on `v*` tags

### v2.5 — LAN cluster
- **Auto-discovery + unified fleet view**: nodes find each other via HMAC-signed UDP
  broadcast beacons (no mDNS) and one node aggregates every node's mappings into a
  single read-only table, each row tagged with its host (name + IP). Opt-in, off by
  default; trust = a shared cluster key. Server-side fan-out to peers' key-guarded
  `/api/cluster/local`; the browser only talks to the node it logged into.

### v2.6 — cluster depth
- **Remote control + edit** from the unified view: operators start/stop/restart **and edit**
  a peer's mappings. Key-guarded peer endpoints (`/api/cluster/control`, `/mapping-data`,
  `/mapping-save`); session-authed proxies validate the target against a known-address
  allowlist, and the edit **form is rendered on the controlling node** (so the CSRF token
  is the browser's) then proxied to the peer with the shared key.
- **Per-node health**: uptime · version · running/total, plus an online/offline indicator
  and a UI banner when UDP discovery can't bind (manual peers still work)
- **Manual peers** (`host:port`) for routed/L3 networks broadcast can't reach, aggregated
  alongside auto-discovered nodes

### v2.6.2 — review hardening
- Full multi-dimension review (engine correctness, web/security, config/packaging,
  design/docs/tests). Net result: no critical bugs — the engine's `_clients` snapshots
  are race-free (synchronous comprehensions), auth/RBAC/CSRF/SSRF model is sound.
- Validate `admin_ui.bind_ip` in `AppConfig.validate()` (clear error instead of a
  uvicorn bind crash on a hand-edited config)
- Closed the top test gap: **per-mapping TLS data-bridge e2e** (`test_tls_bridge.py` —
  verifies the channel is encrypted + plaintext is rejected) and a bind-IP validation case
- Doc accuracy: global logs are size-rotated (distinct from the per-mapping
  100 MB/15-day trim)

### v2.6.3 — RS-485 in the UI
- **RS-485 hardware auto-RTS** (`TIOCSRS485`) is now exposed in the mapping form
  (enable + RTS pre/post-TX delays + RTS-high-during-TX); the engine already applied it
  via pyserial `rs485_mode`. Edit-preservation updated so the form owns the RS-485 fields
  while still carrying over the two it doesn't expose (`hangup_when_done`, `nobreak`).

### v2.7 — connection lifecycle & optional login ([#24](https://github.com/haliskilic/ser2netweb/issues/24))
- **Fix: dead TCP peers are detected.** A client (or connect-out remote / Modbus master)
  that vanished without a FIN/RST — power cut, cable pull, Wi-Fi/VPN/NAT drop — stayed
  `ESTABLISHED` forever on a quiet raw bridge and, with `max_connections=1`, locked
  everyone else out ("Busy"). Every TCP data socket now gets **TCP keepalive**, on by
  default (60 s idle / 10 s interval / 3 probes, per mapping): SO_KEEPALIVE +
  TCP_KEEPIDLE/INTVL/CNT, `SIO_KEEPALIVE_VALS` on pre-1709 Windows, and on Linux
  `TCP_USER_TIMEOUT` (when shorter than the kernel's ~15 min) so the bound also holds
  while data is in flight.
- **Connect timeout** for connect-out (TCP + TLS handshake; default 10 s, 0 = OS default),
  **max connection time** (0 = unlimited), **idle timeout** now also on the Modbus
  gateway; every disconnect is logged with its reason. All in the mapping form.
- **Optional web login:** Settings → Web UI access — switch "Require login" off and give
  visitors a role; signing in still works, the REST API keeps its token, open access
  applies only via IP / localhost / own host name (DNS-rebinding guard, proxy headers
  included), other cluster nodes still need a real login, and open consoles close when
  access is revoked.
- Viewers can no longer read stored MQTT credentials (mapping form / export: operator+;
  viewer API tokens get them redacted). Legacy `idle_timeout_s` values from 2.6.x
  configs are normalised so headless/Docker boots don't fail validation.
- Tests: real **half-open TCP** end-to-end tests on Linux (iptables) **and Windows**
  (WinDivert) in CI — dead client / dead client while streaming / connect-out dead remote
  / dead Modbus master / SYN to a silent host / legacy Windows path, plus a keepalive-off
  control that reproduces the original bug; timer and open-access e2e tests.

### v2.7.1 — long names in the UI, truly standalone binaries ([#26](https://github.com/haliskilic/ser2netweb/issues/26))
- **Web UI:** long mapping names, `/dev/serial/by-id/...` paths, host names and error
  messages no longer push the row buttons out of the panel (they sat up to ~1000 px
  outside it and the page scrolled sideways). Tables wrap long text at separators, row
  buttons wrap inside their cell, below 940 px the lists become cards; header, log and
  console titles wrap too. Checked in a real browser at 1440–390 px in CI.
- **Linux binary runs on glibc ≥ 2.28** (RHEL 8+, Debian 11+, Ubuntu 20.04+…), not only on
  the newest distributions (it needed glibc 2.38): built in an AlmaLinux 8 container with
  a python-build-standalone CPython.
- **No external programs:** "Generate self-signed certificate" no longer needs the
  `openssl` command (made in-process with the bundled `cryptography`); the Linux binary
  finds the distribution's CA bundle on its own (Debian/RHEL/openSUSE layouts); `icacls`
  runs by its full System32 path.
- **Tests:** every PR and release checks the executables — bundle contents (nothing but
  glibc / Windows system DLLs from outside), an empty-`PATH` run, the libraries the running
  process loads, and clean AlmaLinux 8/9, Debian 11/12, Ubuntu 20.04/22.04/24.04,
  openSUSE and Fedora containers; release assets are published only after that passes.

### v2.8.0 — maintenance, security, distribution, features, Turkish UI (issues [#28](https://github.com/haliskilic/ser2netweb/issues/28)–[#32](https://github.com/haliskilic/ser2netweb/issues/32))
- **Maintenance (#28):** `routes.py` split into per-area modules; mypy, coverage, pip-audit
  and Dependabot in CI; dependencies updated (Python 3.10 keeps its last compatible line);
  GitHub Actions on Node 24 and no duplicate push+PR runs; `SECURITY.md`,
  `CONTRIBUTING.md`, `CHANGELOG.md`, templates; complete third-party license texts in the
  executables (`--licenses`) and a replaceable LGPL ldap3.
- **Security & reliability (#29):** trace files confined to `data/traces/` with a size
  limit, rotation and off-loop writes; the session timeout setting takes effect;
  automatic config backups with restore; import preview with merge; audit log viewer;
  Docker image runs as a non-root user with a HEALTHCHECK.
- **Distribution (#30):** Linux arm64 executable, Windows service mode
  (`--install-service`), multi-arch GHCR image, optional Authenticode signing,
  `SHA256SUMS` + build provenance + SBOM.
- **Features (#31):** bind a mapping to a USB device's identity, webhook / e-mail
  notifications, dashboard search/filter/bulk actions, trace download + live hex view,
  Modbus write (FC 5/6/15/16) + Sparkplug B, classic `ser2net.yaml` import.
- **Turkish UI (#32):** the web UI in Turkish and English (reverses the v2.3 decision); logs,
  audit log and REST API stay English.

### v2.8.1 — security release (PRs [#42](https://github.com/haliskilic/ser2netweb/pull/42)–[#46](https://github.com/haliskilic/ser2netweb/pull/46))
- **Engine inputs (#42):** mapping ids validated wherever they enter (completes 2.8.0's trace
  confinement), serial ports must be devices, read-only enforced for Modbus masters and
  MQTT / Sparkplug, single-point MQTT writes, bounded UDP queue and RFC 2217 subnegotiations,
  the Modbus gateway reconnects; file-descriptor and connection limits (admin UI deadlines and
  caps, allow-list before the TLS handshake, select-free serial reads).
- **Fleet & import (#43):** signed cluster requests and replies (raw key only for older nodes,
  switchable), peers called directly at their known address, planned key changes, a new
  identity for copied installs; the classic ser2net import keeps protections or imports
  disabled.
- **Accounts (#44):** LDAPS / StartTLS certificate checks, whole-name group matching, no SSO
  takeover of local or other-method accounts, OIDC hardening (PKCE, https-only), a guarded
  first-run setup, server-side sign-out, credential-safe backup restore, account recovery from
  the command line.
- **Access (#45):** viewers see device output only and no traces; a fail-closed API token role;
  request body limits and bounded failed-sign-in records; one route access matrix in CI.
- **Distribution (#46):** the Windows service in an admin-only location with in-place upgrades
  and an OpenSSL 3.5 build; one instance per data directory; Docker starts despite a rejected
  setting and keeps mounted folders' owners; the standalone executables have the Turkish UI
  again and survive temp cleaners.

### v2.9.0 — the rest of the 2.8.0 review (issues [#48](https://github.com/haliskilic/ser2netweb/issues/48)–[#90](https://github.com/haliskilic/ser2netweb/issues/90), PRs [#91](https://github.com/haliskilic/ser2netweb/pull/91)–[#98](https://github.com/haliskilic/ser2netweb/pull/98))
- **Serial and network (#91):** ser2net's own serial classes (paced Windows writes), listeners
  that bind before the device opens and retry, the configured adapter among identical USB
  adapters, IPv4 + IPv6 listeners, per-mapping TLS checks (CA, pins, client certificates, key
  passwords), telnet BREAK, UDP targets, MQTT for serial mappings.
- **Web security and proxies (#92):** stronger password hashes and per-name sign-in limits,
  cross-site refusals and a renewed CSRF token, trusted proxies and a public URL (serving under
  a path), several instances on one host, privacy controls and `docs/PRIVACY.md`.
- **API, audit and clock (#93):** named API tokens, two-factor sign-in, `PATCH` and a REST
  import, a complete one-line audit log, clock-step-proof durations and UTC offsets.
- **Web UI (#94):** visible errors and results, Settings post/redirect/get, console limits and
  reconnects, a live table that sends only changes, Turkish-aware text, an accurate classic
  import.
- **Config and storage (#95):** typed configuration, one-at-a-time all-or-nothing mapping
  changes, trace deletion, a storage budget and retention, `/metrics` and new notifications,
  an event loop watchdog, reloading `config.json` and admin TLS without a restart.
- **Modbus and MQTT (#96):** length-framed RTU replies, Sparkplug B unit health, a sturdier MQTT
  client with TLS files, bounded in-order writes, unique MQTT identities, typed Modbus points
  with more data types and an editor.
- **CI, releases, distribution (#97):** one `ci-ok` gate, SHA-pinned actions, gated and
  attested releases, SBOM licence ids, systemd units that start on a fresh install, an install
  script, offline installs on ARM and macOS, a `linux/arm/v7` image.
- **Docs (#98):** the READMEs and guides checked against the code, guides for MQTT / Modbus /
  Sparkplug B, moving from the classic ser2net, SSO and Linux serial ports.

### v3.0.0 — ser2netweb (issue [#104](https://github.com/haliskilic/ser2netweb/issues/104), PRs [#105](https://github.com/haliskilic/ser2netweb/pull/105)–[#107](https://github.com/haliskilic/ser2netweb/pull/107))
- **The new name (#105):** ser2net is now ser2netweb, an independent project unrelated to
  Corey Minyard's ser2net: the Python package, the command, the product name, `SER2NETWEB_*`
  variables (the old names still work) and the repository.
- **Distribution (#106):** release files, systemd units, the install script, the Windows
  service and the Docker image under the new name, each moving a 2.x install over; the image
  is published under the old path too.
- **Packages (#107):** `.deb` / `.rpm` packages for amd64 and arm64, and `pipx install
  ser2netweb` from PyPI.

### v3.1.0 — device server, MQTT 5, traces and TLS from the browser (issues [#102](https://github.com/haliskilic/ser2netweb/issues/102), [#118](https://github.com/haliskilic/ser2netweb/issues/118)–[#120](https://github.com/haliskilic/ser2netweb/issues/120), PRs [#125](https://github.com/haliskilic/ser2netweb/pull/125)–[#128](https://github.com/haliskilic/ser2netweb/pull/128))
- **Device server (#120):** packing, one writer with read-only listeners, opening the port
  only while a client is connected, port pools, connect-out failover, and more of a classic
  ser2net configuration imported.
- **MQTT and Modbus (#118):** MQTT 5 per mapping, Modbus pulses and safe values written when
  the broker is away.
- **Operations (#119):** trace files and timed recordings through the REST API, the TLS
  certificate expiry notification, TLS files uploaded in the browser, the clock-step watch.
- **Web console (#102):** xterm.js 6.
- **Packaging (#117, PR [#131](https://github.com/haliskilic/ser2netweb/pull/131)):** signed RPMs, a distribution-package install kind,
  EPEL 10, a conda-forge recipe, nginx reverse-proxy CI.

### v3.1.1 — fleet-view fix, typed web layer (issues [#121](https://github.com/haliskilic/ser2netweb/issues/121), [#109](https://github.com/haliskilic/ser2netweb/issues/109), PRs [#133](https://github.com/haliskilic/ser2netweb/pull/133), [#135](https://github.com/haliskilic/ser2netweb/pull/135))
- The fleet view's peer mapping editor answers a peer's malformed mapping with a message
  instead of HTTP 500.
- `ser2netweb.web` fully type-annotated and checked by mypy in CI.
- The Chocolatey package's title and icon.

### v3.2.0 — CAN buses (epic [#141](https://github.com/haliskilic/ser2netweb/issues/141), issues [#142](https://github.com/haliskilic/ser2netweb/issues/142)–[#153](https://github.com/haliskilic/ser2netweb/issues/153), PR [#154](https://github.com/haliskilic/ser2netweb/pull/154))
- **CAN buses (#142):** USB-CAN adapters shared over the network as a second kind of object
  next to the mappings: SocketCAN on Linux (standard library only; Kvaser Leaf v3 from Linux
  6.9) and python-can (Kvaser CANlib on Windows, #150); classic CAN and CAN FD, error frames,
  error state and counters, bus load; a transmit scheduler with per-client queues, a small
  in-flight window, maximum frame age and stuck detection; a simulated bus. Off by default;
  checked on a Kvaser Leaf v3 with Linux 7.0's `kvaser_usb` and with CANlib 5.53 on Windows.
- **REST API, live stream and pages (#143):** `/api/v1/can`, the WebSocket stream protocol,
  the CAN pages (trace, identifiers, transmit, settings, clients); personal access tokens,
  transmit and settings locks, audit records (#145).
- **Network services (#144):** socketcand, SLCAN over TCP, cannelloni, a live pcapng stream.
- **Recording (#146):** captures with triggers, the flight recorder's export, a continuous
  trace, replay, and a serial + CAN timeline with cross triggers.
- **Decoding (#147):** DBC (and ARXML, KCD, SYM with cantools) signals, ISO-TP / UDS, J1939
  and CANopen, rest-bus simulation, alerts, MQTT and Sparkplug B; **diagnosis and driver test
  tools (#148):** the diagnosis assistant, the health report, the bit-timing calculator and
  bit-rate scan, canfdtest-like and other test jobs.
- **The client package `ser2netweb-can`** (MIT; #149): a command, a python-can interface,
  vcan and Kvaser virtual channel bridges.
- **Packaging (#151):** the optional root helper `ser2netweb-helper.service`, `AF_CAN` in the
  units, the snap's `can-bus`, python-can and cantools in the binaries and the image;
  **exclusive mode (#152):** lending the USB adapter to one PC over USB/IP (experimental;
  Linux `usbip` and usbip-win2 clients); **documentation (#153):** [`docs/CAN.md`](docs/CAN.md).

### v3.3.0 — updates (epic [#161](https://github.com/haliskilic/ser2netweb/issues/161), issues [#162](https://github.com/haliskilic/ser2netweb/issues/162)–[#164](https://github.com/haliskilic/ser2netweb/issues/164), PRs [#165](https://github.com/haliskilic/ser2netweb/pull/165)–[#167](https://github.com/haliskilic/ser2netweb/pull/167))
- **Update check (#162):** a new release from GitHub, a network folder, a web server or
  another cluster node, trusted through GitHub (SHA-256, `SHA256SUMS`, GitHub's
  attestations; no key of ser2netweb's own); admins see it with the command for their kind
  of installation; modes Off, Notify (the default), Download and Automatic;
  `--check-update` and `--make-update-mirror`.
- **One-click install with rollback (#163):** the Windows exe and service, the Linux binary
  under systemd (a root updater that verifies for itself) and pip / pipx; the new version
  checks that what ran before runs again, and a service goes back to the version before
  when it does not; `ser2netweb --update`; the cluster relays verified releases to nodes
  without internet access.
- **Automatic installs and fleet rollout (#164):** patch releases this node verified itself
  install by themselves in a maintenance window (spread over the nodes); minor and major
  releases and anything not verified by the node itself wait for an admin's approval; a
  rollout from one node updates the cluster's other nodes, the chosen node first, then a
  few at a time (`updates.allow_peer_install` on each node).

### v3.3.1 — CAN signals fix (issue [#169](https://github.com/haliskilic/ser2netweb/issues/169), PR [#170](https://github.com/haliskilic/ser2netweb/pull/170))
- A CAN bus's signal databases are read again when they change just as the previous
  reading ends (the change was dropped before).
- The CAN replay and signals tests hold on slow Windows runners.

### v3.4.0 — live and default settings (issue [#175](https://github.com/haliskilic/ser2netweb/issues/175), PRs [#176](https://github.com/haliskilic/ser2netweb/pull/176)–[#178](https://github.com/haliskilic/ser2netweb/pull/178))
- **Live and default settings (#175):** changes of mappings and CAN buses apply live;
  `config.json` keeps the defaults the next start runs; save as default and back to default
  per item or for all, in the web UI, the REST API (1.7.0) and the fleet view; a CAN bus's
  settings panel joins the model.
- **Updates:** pip / pipx go back by themselves when a new version fails its check; a Linux
  update whose updater was killed after the swap is finished by the next run; the approval
  text names this node's own start in the window.
- **Access tokens:** an admin's switch for the accounts' personal access tokens; CAN adapter
  loans end with the token or account they were taken with.
- The user guide in the `.deb` / `.rpm` packages and the distribution recipes; 3.2 and 3.3
  upgrade fixtures; a signal-safe stop of the CAN helper.

### v3.4.1 — port watcher fix, texts for live changes (PR [#181](https://github.com/haliskilic/ser2netweb/pull/181))
- The serial port watcher no longer hands out a stopped scan's port list.
- The web UI says "applied" where 3.4.0 made a change live; a CAN bus's two bit-timing buttons
  say what differs; a start or stop has no "config.json could not be saved" path any more.

### v3.5.0 — update rings and fleet updates (issues [#182](https://github.com/haliskilic/ser2netweb/issues/182), [#183](https://github.com/haliskilic/ser2netweb/issues/183), PR [#186](https://github.com/haliskilic/ser2netweb/pull/186))
- **Update rings:** nodes in the early ring take a release first; the main ring installs it
  automatically only once the cluster's early-ring nodes run it healthy and a set number of
  days has passed; a rollback on an early node holds it. Default: main ring, no wait (as
  today).
- **Fleet updates:** a page in every node to see and update this node, the LAN cluster's
  peers and remote nodes added by address and a least-privilege API token (monitor, or
  monitor and update); HTTPS with a pinned certificate (plain HTTP only on a network the
  admin trusts); an admin-started scan of a subnet (at most a /24) finds nodes without mDNS.

### v3.6.0 — traffic history (issues [#191](https://github.com/haliskilic/ser2netweb/issues/191)–[#194](https://github.com/haliskilic/ser2netweb/issues/194), [#197](https://github.com/haliskilic/ser2netweb/issues/197), [#199](https://github.com/haliskilic/ser2netweb/issues/199), [#201](https://github.com/haliskilic/ser2netweb/issues/201), [#204](https://github.com/haliskilic/ser2netweb/issues/204), [#205](https://github.com/haliskilic/ser2netweb/issues/205), [#221](https://github.com/haliskilic/ser2netweb/issues/221), PR [#224](https://github.com/haliskilic/ser2netweb/pull/224))
- **Traffic history:** every mapping and CAN bus keeps a circular, hash-chained history of
  its sessions, events and traffic (100 MB a line by default, on after the upgrade): the
  History tab with filters, search and Modbus decoded, downloads (text, CSV, JSON Lines,
  pcapng, candump, ASC, TRC, BLF, raw), the REST API and a *History: read* token scope; across
  the LAN cluster and the fleet with a History overview; archive destinations (folder, SFTP,
  FTPS, SMB, WebDAV, S3) and encrypted configuration backups.
- **Replay:** a serial line's range as a virtual device on a TCP port (timed or
  request/response, Modbus/TCP for a gateway); a CAN bus's range to the bus.
- **Change history:** configuration versions with their authors, differences, and a restore
  of one mapping or CAN bus.
- **Console commands and sequences** on the server, XMODEM / YMODEM; **content alerts**.
- **Bootloader environment (preview):** read, compare and write U-Boot environments with
  profiles, snapshots, rollback, webhook resets through a queue per PDU.
- Python 3.15; stop timeouts of 180 s in the service definitions.

### v3.6.1 — history polish, project website, repository layout, SFTP/SMB packaging (issues [#209](https://github.com/haliskilic/ser2netweb/issues/209), [#220](https://github.com/haliskilic/ser2netweb/issues/220), [#225](https://github.com/haliskilic/ser2netweb/issues/225)–[#229](https://github.com/haliskilic/ser2netweb/issues/229))
- **Traffic history:** shared CPU budget with equal per-call shares and priority for
  at-risk archive destinations (#226); content-alert matches recorded as line events in
  history (#227); optional folder allow list (`history.archive.allowed_folders` /
  `SER2NETWEB_ARCHIVE_FOLDERS`) for folder archive destinations (#228).
- **Project website:** bilingual landing page and MkDocs documentation site at
  `https://haliskilic.github.io/ser2netweb/` published alongside the signed package
  repositories (#220).
- **Repository layout & READMEs:** tool configs in `pyproject.toml`, grouped directories
  for requirements, packaging, tools, maintainer docs and tests, shorter TR/EN READMEs with
  screenshot gallery and `docs/README.md` index (#209).
- **Packaging:** SFTP (`asyncssh`) and SMB (`smbprotocol`) archive extras added to the
  Homebrew formula (pure Python; `bcrypt` left out) and distribution recipes wherever
  packaged (#229).
- **Fixes & hardening:** persisted archive-missed count with admin acknowledgement,
  code-scanning hardenings, Turkish UI translations, OpenAPI and `--help` completeness,
  bootloader profile mapping names, and `test_update_follow` race fix (#225).

### v3.7.0 — centralized RFC 5424 Syslog, Prometheus/Grafana templates, website gallery (issues [#235](https://github.com/haliskilic/ser2netweb/issues/235)–[#237](https://github.com/haliskilic/ser2netweb/issues/237))
- **Centralized Syslog (RFC 5424):** non-blocking background streaming of audit records,
  alerts, and service logs over UDP, TCP (octet-counting/newline), and TLS 1.2+ with
  optional CA verification, personal-data masking, live reload, Settings UI + test button,
  and `ser2net_syslog_*` Prometheus metrics (#235).
- **Prometheus & Grafana monitoring pack:** official importable Grafana dashboard (28
  panels, 54 metrics), 16 Prometheus alert rules, scrape job snippet, and `docs/MONITORING.md`
  validated against `METRIC_INFO` (#236).
- **Website enrichment:** bilingual EN/TR screenshot gallery with progressive `<dialog>`
  lightbox, 3-stage architecture diagram, and Monitoring & Syslog feature card under strict
  CSP (#237).
- **Hardening & maintenance:** CAN lend tick lock serialization, Docker OS security
  upgrades, and refreshed dependency locks (#231, #234).

### v3.7.1 — Settings hotfix (issue [#241](https://github.com/haliskilic/ser2netweb/issues/241))
- **Settings page HTTP 500 fix (#241):** moved the `since` and `chain` Jinja macros outside
  `{% if hv.lines %}` in `settings.html` so **Settings → Traffic history** renders cleanly
  when all mappings and CAN buses are deleted while deleted lines still hold history on disk,
  with regression and template macro-scope checks.

### v3.7.2 — fixes from the test coverage work (issue [#246](https://github.com/haliskilic/ser2netweb/issues/246))
- **Tests:** about 860 new tests (117 files) cover 98.8% of the lines; `run_all.py -j N`
  runs test files side by side (CI four at a time); CI coverage floor 95% of the lines
  (#247, #248).
- **Fixes for what the new tests found, each with a regression test:** stops that could hang
  on Python 3.10/3.11, a config.json that isn't a JSON object refused at start, ser2net
  import (NUL in a port, YAML quotes and escapes), traffic history (damaged block length
  after a crash, clock step after a failed write, session id wrap, TLS replay), console
  sequences and content alerts (lookahead across reads, encoding error, overlapping hex
  rules, untestable rules refused), bootloader environment (`?wait=` refused, missing
  profile), CAN data (unreadable uploads, CSV/pcap rows, signal values, DBC values, files
  left open, paused recording, stopped replay totals, Kvaser status source), updates (Fleet
  deadline, pip way back, deep JSON, relay cut downloads and file handles).

### v3.8.0 — bootloader settings per mapping, a simpler mapping row (issues [#251](https://github.com/haliskilic/ser2netweb/issues/251)–[#253](https://github.com/haliskilic/ser2netweb/issues/253))
- **Bootloader per mapping (Preview):** a mapping's bootloader type (none, U-Boot, other) and
  how its board is reached (prompt, autoboot stop, reset incl. PDU webhooks, pacing, Linux
  login, a custom bootloader's commands, their secrets) move from the profiles to the mapping
  form; every bootloader job uses them (#251). The first start moves them from each default
  environment's profile; going back to 3.7.2 keeps working.
- **Bootloader in the mapping row and console:** a tag, the board's state against its default
  and a Bootloader button where one is set; the Bootloader page's parts moved to Settings →
  Bootloader profiles and to the console's pane (snapshots, compare with another board, jobs)
  (#252).
- **A simpler mapping row:** Console and History; Log and Trace files are History's tabs;
  "All history" in the top bar; a Log tab on the CAN bus page (#253).
- **Tests:** a weekly flake hunt (the whole suite three times on Linux and Windows) (#254).

### v3.9.0 — a mapping's bootloader in change history and export/import; keep a version (issues [#257](https://github.com/haliskilic/ser2netweb/issues/257)–[#259](https://github.com/haliskilic/ser2netweb/issues/259))
- **Change history:** a mapping's board settings and default environment are part of the
  mapping in comparisons and in its own history, and an admin's *Restore as it was* puts
  them back (never with the version's secrets) (#257). The history itself — versions, any
  two compared, one mapping or CAN bus restored — shipped in 3.6.0.
- **Export / import:** a mapping's bootloader travels with it (board settings without
  secrets, default environment, the profiles they name), also when only a backup's mappings
  are restored (#258).
- **Keep a version:** an admin keeps up to 10 versions with a note; they are never pruned
  (#259).

### v3.10.0 — a website for first-time users, the guide as topic pages, an easier-to-read web UI (issues [#263](https://github.com/haliskilic/ser2netweb/issues/263)–[#265](https://github.com/haliskilic/ser2netweb/issues/265))
- **Website:** a landing page for first-time users in English and Turkish, found by search
  engines and AI assistants (sitemap, `llms.txt`, IndexNow); a short English README that
  links to it (#263).
- **Guide:** 23 topic pages per language instead of one long page, five use cases, a
  Markdown copy of every page; old links land on the new pages (#264).
- **Web UI:** a summary strip that filters the dashboard, a *More* menu per row, the
  mapping form folded into sections with "N changed", larger text and clearer controls,
  grouped CAN tabs, a crosshair on CAN plots; form posts unchanged for older peers (#265).

---

### v3.11.0 — the UI pass finished, every documentation page in Turkish too (issues [#269](https://github.com/haliskilic/ser2netweb/issues/269)–[#283](https://github.com/haliskilic/ser2netweb/issues/283))
- **Web UI:** the CAN bus form in sections with "N changed" and a sticky bar (#270); an
  index of the Settings page (#271); the CAN buses' list and the cluster peers with the
  dashboard's row and *More* menu (#272).
- **Fixes:** account commands across a clock step (#269); CAN requests and MQTT commands
  right after a database upload (#276, #280), database deletes and E2E rules during a reading
  (#281, #282); clicks lost in CAN lists that redraw (#277).
- **Documentation:** the site grouped by what the reader wants to do (#273); every page in
  English and Turkish, with a test that keeps them paired (#278); *Upgrading* and
  *Troubleshooting* pages (#283); the .deb / .rpm install every page.

### v3.12.0 — every frame of a REST CAN send accounted for, a busier bus for a lone sender (issues [#290](https://github.com/haliskilic/ser2netweb/issues/290)–[#294](https://github.com/haliskilic/ser2netweb/issues/294))
- **CAN:** a REST send's batch with each frame's final result, a bounded wait and a cancel,
  waiting on the event loop (#290, REST API 1.13.0); a burst for a lone sender on adapters
  that confirm each frame, on by default (#291).
- **Fixes:** clicks on a row a refresh just brought in (#292); the .rpm owns its
  documentation folders (#293); SFTP servers that sign only with SHA-1 RSA get a clear reason
  and a way to confirm a newer host key (#294).

### v3.12.1 — a review of the whole code base
- **Fixes in every area**, each with a test: serial lines and clients, the Modbus gateway and
  MQTT, CAN, traffic history and archives, the console and the bootloader environment,
  sign-in, settings, updates and the fleet, Windows and the packages, the REST API and the
  pages.
- **Documentation** checked against the code, in English and Turkish.
- **Notices:** e-mail through Microsoft 365 with a password; `ser2netweb-can` 0.1.1.

### v3.13.0 — AI assistants, tools for working on a board, Modbus with several masters, Home Assistant
- **AI assistants (MCP):** reading tools for the lines, their status and the traffic history at
  `/mcp`, off by default.
- **Console and REST API 1.14.0:** the device's last output when a console opens; DTR / RTS with
  named line actions; BREAK lengths and SysRq keys; marks in the traffic history; one call that
  sends bytes and answers with the device's reply.
- **Modbus gateway:** a pause for silent units, requests that go first, masters that speak RTU
  over TCP, answers from memory, statistics per unit; the echo of RS-485 adapters taken out of
  other mappings too.
- **Integrations:** Home Assistant by MQTT discovery; alert mail through Microsoft 365 without a
  password; domain and claim rules for single sign-on, whose accounts now belong to one person at
  the provider.

### v3.14.0 — AI assistants at work in a lab ([#300](https://github.com/haliskilic/ser2netweb/issues/300), [#301](https://github.com/haliskilic/ser2netweb/issues/301), [#302](https://github.com/haliskilic/ser2netweb/issues/302), [#303](https://github.com/haliskilic/ser2netweb/issues/303))
- **Assistant tokens:** chosen lines, and for each action no, yes or ask first; an end date; the
  same limits over MCP and REST.
- **People first:** reservations, an Assistants page with approvals and *Pause all*, *Take over*
  and *Keep assistants off* in the console.
- **MCP tools that act:** commands with their answers, DTR / RTS, BREAK, saved sequences, CAN
  frames, Modbus points, restart.
- **Guide:** *AI assistants in a lab*, with a use case for shared boards.

## Planned

### When hardware is at hand
- Bootloader environment on real boards (U-Boot over serial, PDU resets), then the Preview
  badge goes
- RTU inter-frame tuning for the Modbus gateway
- CAN: full load at 1 Mbit/s on real adapters; J2534 in exclusive mode on a borrowed
  adapter; the TX rate through CANlib on Windows and CANlib's classic default sample point;
  a burst for python-can adapters without transmit confirmations (PCAN, IXXAT, Vector,
  slcan), once it can be checked on them

### Icebox / conditional
- Thread-per-port serial backend — only if a real Windows high-throughput /
  tight-timing need emerges (current asyncio path handles 24+ full-duplex fine)
- Pluggable persistent session store

> Note: mDNS/zeroconf advertising is intentionally **not** on the roadmap; LAN cluster
> discovery uses signed UDP broadcast instead.

---

## Per-release definition of done
What a change and a release need (tests, `tr.json`, both READMEs and the guides in `docs/`,
the CHANGELOG, upgrade fixtures, screenshots when the UI changed, the release steps):
[CONTRIBUTING.md](CONTRIBUTING.md#releases) and the pull request checklist.
