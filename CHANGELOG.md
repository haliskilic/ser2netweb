# Changelog

All notable changes to ser2netweb. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/). Detailed notes for each version:
[GitHub Releases](https://github.com/haliskilic/ser2netweb/releases) and [ROADMAP.md](ROADMAP.md).

## [Unreleased]

## [3.14.0] — 2026-12-26
AI assistants can work on a lab's boards, not only read them: with a token that is limited to
the lines and the actions you choose, a person who can be asked first, and people who always come
first on a line. No assistant can act until you make such a token.

### Added
- **Assistant tokens** (*Settings → Assistant tokens*) for AI assistants and test rigs belong to the
  account that makes them and reach only the lines you choose: one token for as many as you tick.
  Reading is allowed or not; sending, reset lines and BREAK, saved commands and restart are each
  *No*, *Yes* or *Ask first*; where a reset asks first, a saved sequence that resets the device asks
  too. They have an end date and, if wanted, a time after which they only read. Operators make them
  for their own work; admins see, pause and revoke all of them and can switch them off. The same
  limits hold over MCP and the REST API.
- **AI assistants can work on devices (MCP):** with an assistant token an assistant can send a
  command and read the answer, switch DTR / RTS, send a BREAK, run saved commands and sequences,
  send CAN frames, read and write Modbus points, reserve a line and restart it. One call can reset a
  board and stop its boot countdown. A call repeated within two minutes after a lost connection is
  told what the first one did; it sends nothing a second time.
- **Assistants page:** who works on which line, what waits for a person's yes (with exactly what
  would be sent, also the steps of a saved sequence), what became of it, the last actions, and
  *Pause all assistants*.
- **People come first:** typing or acting on a line ends what an assistant does there at once, and
  no assistant interrupts a job somebody else started. The console and the CAN pages show an
  assistant at work, with *Take over* and *Keep assistants off* (which outlasts a restart, as the
  pause does); the tables of mappings and buses and the traffic history name it too. After a *No*
  a token can't ask again on that line for a while, unless a person lets it (*Ask again now*).
- **Reservations:** an assistant or a script reserves a line, so that two of them don't work on
  the same board; a reservation ends by itself when it is not used.
- **LDAP / SSO accounts:** an assistant token rests when its account has not signed in for 30 days
  (adjustable). The same can be set for access tokens, off by default.
- **REST API 1.15.0:** `/assistant-tokens` (with `ETag` and `If-Match`) and `/assistants` with its
  approvals, reservations and lines kept off; features `assistant-tokens`, `assistants` and
  `mcp-act`. Refusals name their reason.
- **Audit log:** what an assistant token does, a person's yes and no, and what nobody answered;
  above 60 records a minute the rest of that minute is summed. What ser2netweb itself refuses to a
  token is among the last actions on the *Assistants* page and, for MCP, in `all.log` with its
  reason.
- **Guide:** *AI assistants in a lab* and a use case for shared lab boards, in English and
  Turkish.

### Changed
- **The path of the public URL** can't begin with `/assistants` any more; a stored one is left out
  with a note.
- **Last sign-ins** of LDAP / SSO accounts are kept in `sign-ins.json` in the data folder. Whether
  an account counts as unused no longer depends on how far back the audit log reaches.
- **Restore preview:** it lists assistant tokens with their lines and rights.
- **Going back to 3.13** drops the assistant tokens, *Pause all assistants* and the lines kept off;
  3.13 refuses such tokens. Access tokens that rest work again there.

### Fixed
- **Traffic history:** a mark set after the system clock was set back no longer waits at the last
  mark's time until the clock has caught up.
- **CAN:** a replay from the traffic history shows the frames' real duration once its first loop
  has been read, not an estimate.
- **Traffic history:** a replay on any free port could end after a second (“port taken by a
  mapping”) where the system hands out free ports in their order (Windows) and several mappings
  that were not running had the next ones.

## [3.13.0] — 2026-12-26
Reading the lines from an AI assistant, more tools in the console and over REST for working on
a board, a Modbus gateway that copes better with silent units and several masters, and Home
Assistant. New settings are off, or keep the behaviour of 3.12, except for the two items under
*Changed* about the console and single sign-on.

### Added
- **AI assistants (MCP):** an assistant that speaks the Model Context Protocol can list the
  lines, see their status, read what the devices sent and search the traffic history at
  `/mcp`, with a REST API token. It only reads, and is off by default (*Settings → AI
  assistants*).
- **Console, the device's last output:** a console opens with what the device sent last (16 KB;
  `options.console_replay_kb`, 0 to 256, 0 = off), marked as earlier output. Terminal queries
  in it are not answered.
- **DTR and RTS** can be switched from the console, over REST (`/mappings/{id}/lines`) and in
  sequences, with named line actions per mapping, such as a board's reset.
- **BREAK:** a length per mapping (`options.break_ms`), a long or repeated BREAK and Linux SysRq
  keys from the console and over REST (`POST /mappings/{id}/break`), and a length for a
  sequence's BREAK. Keys that stop or restart the machine, or make its disks read-only, ask
  first.
- **Traffic history, marks** set from the console, the History tab or REST. `from` and `to` take
  `mark:<id>` or `no:<record>`, also on the command line.
- **REST API 1.14.0:** `POST /mappings/{id}/exchange` sends bytes and answers with the device's
  reply, ended by a pause, a delimiter, a length or a pattern; an error after the bytes went
  out says so (`sent`).
- **RS-485 adapters that return what is sent:** *The adapter returns what is sent (echo)* takes
  that echo out of raw mappings and serial bridges too; a Modbus gateway still notices it by
  itself.
- **Modbus gateway:**
  - a pause for units that don't answer, so a slave that is switched off no longer holds up the
    others;
  - writes, the requests of high-priority masters, or both can go first;
  - masters that speak RTU over TCP, alone or beside Modbus/TCP ones;
  - reads can be answered from what was read a moment ago;
  - statistics per unit in a **Modbus** tab, the status and `/metrics`.
- **Home Assistant:** *Announce to Home Assistant* makes a mapping, its Modbus units and points,
  or a serial line appear there by MQTT discovery; points take a unit, a device class and a
  state class.
- **E-mail through Microsoft 365 without a password:** notifications can use an app
  registration instead of a mailbox password (guide: *Alert mail through Microsoft 365*).
- **Single sign-on:** *Allowed domains* and *Required claims* limit who may sign in. Settings
  warns when any Google account would get the default role, and asks for a confirmation when new
  rules could shut out the last admin.

### Changed
- **A console no longer opens empty**, and viewers see the earlier output too: what the device
  sent, which includes typed text that it echoes. Set *0* where that is not wanted.
- **Access tokens** with the scope *History: read* also reach the reading tools at `/mcp`, once
  an admin has switched them on.
- **The path of the public URL** can't begin with `/mcp` any more; a stored one is left out with
  a note.
- **Going back to 3.12** drops the new settings, and they are at their defaults after the next
  update. E-mail goes back to the stored SMTP server; single sign-on admits everyone the groups
  and the default role allow, and forgets whose account is whose; sequences with a DTR / RTS step
  or a BREAK length stay in the library but can't run. Switch *Announce to Home Assistant* off
  first, or its entities stay there.

### Fixed
- **Users:** the last admin who can sign in can no longer be demoted or deleted when the only
  other admin is an LDAP or SSO account whose last sign-in was refused. Switching LDAP or SSO
  off, restoring a backup and reloading the configuration no longer count such an admin either.
- **Open on connect:** a very short use of the port gets the whole linger time; the port could
  close at once before.
- **Updates:** with the web UI's address or port set in the environment (containers, the install
  script), an update alone no longer rewrites `config.json` to add new settings at their defaults.
- **Windows:** a time without an offset that Windows can't convert, such as one in the year 1, is
  refused as not a time; the REST API's traffic history answered with an internal error.

### Security
- **Single sign-on:** an account now belongs to one person at the identity provider (the ID
  token's `sub`). Somebody else with the same user name can no longer sign in to it. Existing
  accounts are bound at their next sign-in. If the provider was set up anew, *Settings → Users →
  Forget who signed in* lets everyone back in with their tokens.

## [3.12.1] — 2026-12-25
This release is the result of a review of the whole code base, which found and fixed several
hundred bugs. It adds little, but some things behave differently after the update: read
*Changed* first.

### Added
- **Microsoft 365 e-mail:** *Settings → Notifications* and the start-up log warn when
  notifications sign in to a Microsoft mail server with a password. Microsoft turns that
  sign-in off by default for existing organizations, step by step from the end of January 2027;
  the warning and the guide say what helps.
- **Linux, CAN adapters with several channels:** `:N` after the serial number or port selects
  channel N.
- **ser2netweb-can 0.1.1:** `dump --interface NAME`; `attach --replay` (see *Changed*); the
  library has `status()` and `periodic` events. Update it on the developer PCs too.
- **REST API:** `"drop_live": true` for `POST /api/v1/updates/install` installs although live
  changes are not saved as default; a CAN bus's `GET …/frames` says when the bus's run started.

### Changed
- **Braces in console commands and sequences go out as typed**, so JSON such as
  `{"cmd":{"led":1}}` arrives whole. Up to 3.12.0 every `{{` and `}}` was sent as one brace;
  doubled braces are now sent doubled. Saved items are not changed: a note at each start names
  those that go out differently; write one brace where one is meant. `{{name}}` stays the text
  `{name}`.
- **LDAP:** a server name that begins with `ldaps`, entered without `ldap://` or `ldaps://`,
  now has its certificate checked. With a CA of your own, set *CA certificate file* before the
  update. A user whose groups can't be read is refused at that sign-in (the role stays); an
  answer of the directory that takes over 20 s is given up.
- **LDAP and SSO accounts:** a sign-in refused because the groups give no role any more ends
  the account's sessions and suspends its access tokens, until a sign-in gives it a role again.
- **`null` in a protective switch** (login required, certificate checks), in `config.json` or a
  REST body, now means the switch's default; it was read as off. The same goes for
  `serial.exclusive` and `network.tcp_keepalive`. An account's role in other letter case
  (`Admin`) is that role; it was read as viewer. A load note names what was read so.
- **python-can:** the `can` extra takes versions below 4.7 (not tested with ser2netweb yet).
- **ser2netweb-can `attach`** leaves out frames older than a second after a break of the
  connection and counts them; `--replay` writes them as before. A second bridge between the
  same bus and interface is refused.
- **CAN limits and simulation:** 256 periodic frames per client and 1024 for all clients of a
  bus; 4 running serial + CAN timelines per user and 16 in all, and ended ones go after a day.
  `signals.autostart` starts the simulation about a second after the bus can send.
- **CAN adapters:** a Vector, IXXAT or neoVI bus now uses its stored serial number; a wrong
  one, ignored before, makes the bus report the adapter as missing. A Vector serial number that
  is not digits only is still ignored, with a warning.
- **CAN `expect` jobs:** without a stimulus the times count from the first frame that matches,
  not from the start. The result lists the first 200 entries of each kind; `missing_count`,
  `different_count`, `extra_count` and `timing_count` have the full numbers.
- **CAN commands over MQTT and signal values:** `fd`, `brs` and `rtr` must be true or false, as
  in the REST API; an `id` or `data` given as a number is still read by its digits as hex, and
  the log says so once. A value name that stands for several numbers, or a signal the given
  multiplexer value does not select, is refused with the reason.
- **Audit log:** a client's CAN sends are recorded at once, then at most once a minute per user
  and address, with the number of frames.
- **Archives in a folder:** when a destination's folder is gone after it had files (a share
  that is not mounted), the round fails and says so; the folder is not made again on the local
  disk. To begin a new archive there, make the folder by hand.
- **BLF downloads** of the traffic history leave out frames that were refused, expired or
  failed; the text formats keep them with a comment.
- **Bootloader environment:** an apply whose backup can't be kept on disk stops before it
  writes. Over REST, one that names neither a profile nor a text but holds other fields is
  refused (it wrote the default environment), and so are files that are not UTF-8 and new
  webhook URLs with a user name and password in them (use the header line).
- **Modbus gateway:** after an unanswered request the next read may go on the bus twice. The
  first single write after the port opens follows a read of its address if nothing was read
  yet: up to a response timeout later when the unit doesn't answer that read.
- **REST API:** an unknown path or method answers 404 / 405 as JSON, not text.
- **Mappings export:** an operator's has no CAN buses any more; an admin's has them.
- **Command line:** `history verify` and `history export` end with status 2 where there is no
  history; `--install-service --data-dir` refuses a folder with other files in it, and the
  Linux binary run by hand installs one release per run.
- **Docker, systemd:** where `/data` belongs to a user but to root's group, the server runs
  with group 10001 and can't read files open only to root's group. The units no longer set
  `ProtectClock=`, which on older systemd may keep the service from opening serial ports.
- **Going back to 3.12.0:** `config.json` loads as it is, but suspended access tokens of LDAP /
  SSO accounts work again: delete those that should not first. Console items send one brace for
  `{{` and `}}` again, nested JSON included. An adapter named with `:N`, or on Linux by a
  Kvaser's short serial number, is not found: write the plain value first. Lost are a release
  kept through a failed update check and the archive's list of skipped record numbers.

### Fixed
**Serial lines and clients**
- What a client sent before it left is written whole: *Open the serial port only while a client
  is connected* closed the port 2 s after the linger, a job was cut when the device answered
  meanwhile, and RFC 2217 settings changed while data was still going out.
- *Close-on* text: a client that sends something just as its connection is closed no longer
  loses the output it has not read yet; ser2netweb waits up to 2 s for it (not with TLS).
- A port could stay open and locked after a stop; clients that had left kept their place, and
  one that gave up waiting could take a connected client's.
- Editing a mapping bound to a USB adapter no longer binds it to the one now at its port.
- Notifications: a serial device missing at the start is always reported, *data again* only
  when data came. A webhook that doesn't answer no longer delays the e-mail, nor one refused
  recipient the others' message.

**Modbus gateway and MQTT**
- A reply later than the response timeout could be taken as the value of the next read, of
  another register. Such a read is now made again.
- With an RS-485 adapter that echoes, a single write the unit refused or did not answer was
  reported as done. A pulsed coil is always switched off again, also when the mapping is
  stopped. A safe value waiting for a busy bus is not written once the broker is back.
- MQTT: a topic that is not UTF-8, or an unexpected error, no longer ends the connection for
  good. Sparkplug B: births after a lost connection, `bdSeq` and refused DCMD points are right.

**CAN**
- An adapter that is slow or takes no frames no longer holds up the web UI or serial lines.
- `tx.allow_ids` and `mqtt.frame_ids` written as a JSON list no longer allow every identifier.
- Transmission no longer stops for good after a receive overflow or repeated bus-offs; on
  Windows several clients are no longer limited to about 400 frames/s.
- PCAN silently ran 500 kbit/s for rates such as 83.333 kbit/s; CAN FD works on PCAN and SLCAN.
- Transmit and settings locks outlast a restart of the bus; jobs and replays that send end once
  whoever started them may not transmit any more.
- Signals: every page of a multiplexed message is listed, sent and published over MQTT;
  messages longer than 8 bytes go out as CAN FD; more spellings of DBC files are read.
- Recordings, captures and replays: frames were lost or written twice at a trigger, a clock
  change or on a busy bus, or overwritten by a recording begun at the same moment.
- CAN over MQTT and long socketcand ISO-TP transfers work on slow connections and buses. Alerts
  also tell of a bus-off that was over at once, and of the end of what they reported.
- ser2netweb-can and python-can keep up with steady traffic and bursts, and connect again after
  any failure with the right periodic frames; frames the network held back too long are
  dropped.

**Traffic history and archives**
- **An archive destination for chosen lines** became *every line* when saved with none ticked.
- A line whose new segment could not be begun once (a full disk) records again once it can.
- History that can't be read shows as a gap and ends a download; it was silently left out.
- On an almost full disk no more old history is deleted than needed (btrfs, ZFS, snapshots);
  reading a slow line and archiving take far less memory.
- FTP(S) and WebDAV archives work with more servers, Nextcloud among them; an upload missed
  while ser2netweb was off is made at the next start.

**Console and bootloader**
- A console sequence no longer goes on when an error text came together with the prompt, and a
  check looks through at least the last 128 KB of the output (a regular expression: 64 KB).
- Slow regular expressions in content rules, captures and timelines no longer stop the server.
- **Bootloader environment:** characters lost while it is read are noticed, not stored later;
  *Several boards* gives each board its own values.
- Boards that run Linux are reached with bash 5.1 and later, busybox and slow logins, and a
  stopped job leaves no login open.

**Accounts and settings**
- A TLS certificate with an unusual name no longer keeps ser2netweb from starting.
- An SSO provider that doesn't answer no longer holds up serial ports and other sign-ins; once
  corrected, it works at the next try. LDAP: StartTLS with `ldaps://` works.
- A port pool with a number as bind IP was saved, and ser2netweb then did not start.
- `config.json` edited by hand: a byte order mark no longer stops the start; an edit in another
  encoding no longer makes every save fail, and one the service can't read is no longer
  overwritten: both are kept in `backups/`.
- **Importing a file again** loses no mapping or bus, keeps what the file doesn't say (alerts,
  passwords, fixed and enabled mappings), and the preview shows all that changes.

**Updates and fleet**
- A rollout noted a node as *skipped: offline* while it installed the release; a skipped first
  node's part goes to the next one.
- pip installations: a stop while pip works no longer leaves ser2netweb unable to start. The
  Linux binary run by hand keeps working after an update until its restart.
- One failed check no longer takes away the release found; a damaged manifest no longer blocks
  it; an approval holds only for its reasons; *Automatic* does not install again what was taken
  back, and waits for a running console sequence or file transfer.
- Fleet view: a TLS mapping on another node can be edited, and what was typed is kept when that
  node does not answer. A remote action has 20 s; unanswered, its outcome is shown as not
  known.

**Windows and packages**
- `--install-service` can upgrade a failing service, and `--uninstall-service` leaves other
  programs' services and files alone. A new service named like one of the data folder's own
  folders lost its files at the default service's next start: now refused.
- .deb / .rpm start where `/tmp` is `noexec`; `start.bat` finds a suitable Python.

**REST API and pages**
- Malformed values, too deep nesting and text with half an emoji answer 400 with the reason,
  before anything is changed; a `config.json` that can't be written answers 500 `save_failed`,
  for the Fleet's nodes too (it was 409).
- *Create* / *Apply* did nothing when a hidden field was wrong; late answers no longer replace
  a form or a search opened since; pages that get no answer say that they are not up to date.

### Security
- Stored passwords, tokens and webhook addresses no longer appear in load notes, logs, job
  results or ser2netweb-can's messages; those in a CAN adapter's python-can arguments are
  masked.
- An operator's mappings export no longer holds the CAN buses' MQTT passwords.
- Viewers no longer see what a console job typed or the device answered in a line's history and
  a mapping's log, text sent to a serial device in a CAN capture's status and the bus's log,
  nor the details of events of another node's lines.
- Wrong current passwords in *Two-factor sign-in* settings and failed SSO sign-ins are limited;
  a password changed while the old one is being checked wins, and a request whose session or
  token ended while it was being received does nothing. `ser2netweb --update` run as root works
  in the data folder as the account that owns it.
- Syslog's *Leave out personal data* covers the account names in every line; CSV downloads of
  the traffic history also guard cells against formulas after a `;`.
- Update commands with this installation's paths are whole only for admins and Fleet tokens.

## [3.12.0] — 2026-12-23
### Added
- **The outcome of every frame of a REST CAN send** (#290): `POST /api/v1/can/buses/{id}/send`
  answers with `batch` and `done`; `GET …/send/{batch}` gives the send's state, summary and
  each frame's final result (`?results=false` for the summary only, `?wait=` up to 30 s for
  the send to end first); `DELETE …/send/{batch}` drops its frames still queued (`failed`,
  `cancelled`); the send's `?wait=` takes 0–30 s (1 s by default, as before). A batch belongs
  to its sender and admins and is kept 10 minutes after it ends, at most 64 per bus and 16
  running per sender per bus. REST API 1.13.0, feature `can-send-batch`.

### Changed
- **A burst for a lone CAN sender** (#291): when the adapter confirms each frame it sends
  (SocketCAN, Kvaser through CANlib, python-can's virtual bus, the simulated bus) and one
  client sends alone, up to 8 ms of bus time (at most 32 frames) waits inside the adapter
  instead of the window of 4 once the bus has acknowledged its first frames, so a bulk send
  keeps the bus busy (simulated bus, loaded machine: 500 kbit/s 40–64 % → 63–98 %, 1 Mbit/s
  22–40 % → 51–88 %). Another client's frame waits behind at most one burst; the window comes
  back as soon as a second client or a periodic frame sends, a frame isn't acknowledged or the
  path is stuck. New setting *Burst for a lone sender* (`tx.burst_ms`, 0–50 ms, **on by
  default at 8 ms**; `0` restores the earlier scheduling). With SocketCAN a burst holds at most
  the interface's `txqueuelen` (10 by default). python-can interfaces without transmit
  confirmations keep the window as before.
- **REST CAN sends** (#290): a frame's `max_age_ms` above 600000 (10 minutes) counts as
  600000. When a send ends (its bus stopped, restarted or was deleted, or its time limit
  passed), a frame without a final result — still queued, or already in the adapter, which
  may have gone out all the same — is reported `failed` `session-closed` instead of staying
  `queued`; the CAN page's send shows a readable text for it.
- **SFTP archive destinations no longer accept SHA-1 RSA (`ssh-rsa`) signatures** (#294):
  asyncssh 2.25 in the executables, the image and the .deb / .rpm. A server with only an RSA
  host key signed that way (OpenSSH before 7.2 or Dropbear before 2020.79, e.g. an old NAS)
  now gets "no host key type in common with the server" and what to do, instead of "the SSH
  connection failed (KeyExchangeFailed 3)". A destination that confirmed such a server's RSA
  key shows another host key the server offers, with its fingerprint and a warning to confirm
  it only if the server was given that key; one whose confirmed Ed25519 or ECDSA key type the
  server no longer shows says so. RSA private keys are refused by such servers too: use
  Ed25519 or ECDSA.
- Dependencies updated in the executables and the Docker image: asyncssh 2.25.0, authlib
  1.9.12, cantools 45.4.0, PyYAML 6.0.5, urllib3 2.8.1 (#286, #287).
- **Going back to 3.11.0:** the CAN buses' *Burst for a lone sender* (`tx.burst_ms`) is
  reported as unknown and left out at the first save (3.11.0 sends with the window alone);
  the REST sends' batches are kept only in memory.

### Fixed
- **REST CAN sends that wait** (#290): the wait of a send whose frames are not all out yet,
  and of `POST …/signals/send`, runs on the event loop instead of holding one of the server's
  worker threads, and a stopped bus ends it: many such sends on a bus nobody acknowledges no
  longer hold up the adapter list, serial port opens, config saves and other calls. Polling a
  send's batch adds no lines to the activity log.
- **A click on a row just refreshed** (#292): a row's button clicked just after a periodic
  refresh brought the row in (mappings, LAN cluster, CAN buses, logs, fleet views) did
  nothing for 20 ms; rows now take clicks at once.
- **The .rpm owns its documentation folders** (#293) under `/usr/share/doc/ser2netweb`, so
  removing it removes them too (the .deb already did).
- **SFTP host keys** (#294): a host key confirmed, or another server or port set, while an
  archive round was connecting is no longer undone by what the old server showed.
- **CAN over MQTT, batch mode:** the first batch after the bridge starts waits `batch_ms`
  too (it went out at the first look).

## [3.11.0] — 2026-12-23
### Added
- **Settings: an index of its sections** (#271): beside them on a wide screen (1100 px and
  wider), in view while the page scrolls and marking the section you are reading; folded
  under *On this page* at the top in a narrower window. It lists only the sections your
  role sees, in six groups, and a link like `/settings#notifications` marks its section.
- **Every documentation page in English and Turkish** (#278): the 13 topic guides that were
  English only (CAN in depth, Docker, Windows, the package repositories, serial ports on
  Linux, virtual COM ports, moving from ser2net, the MQTT / Modbus / Sparkplug B reference,
  LDAP / AD and OIDC, reverse proxy, monitoring, packaging, code signing) have Turkish twins
  under `docs/tr/`, with the same sections. On the site the Turkish navigation and start
  page list only Turkish pages, and each pair is named for search engines (hreflang).
- **Two guide pages, in English and Turkish** (#283): *Upgrading* — what the first start of
  each release changes, REST API compatibility (with a measured run of 3.6.1's REST calls
  against today's: only bootloader jobs on a mapping without bootloader settings answer
  differently since 3.8.0), the web UI's changes, going back step by step, clusters with
  mixed versions — and *Troubleshooting*, 19 common questions with short answers and links.

### Changed
- **The CAN bus form** (new and edit, #270) is laid out like the mapping form: the
  essentials first (name, adapter, bit timing, listening or taking part), the other
  settings in folded sections with a line saying what is in them and an "N changed" badge,
  a section index beside the form on a wide screen, hints under their fields, and the
  buttons in a bar that stays at the bottom of the window, with *Delete* last and apart.
  The settings it sends are unchanged.
- **The CAN buses' list and the LAN cluster panel's peer rows** follow the dashboard's row
  (#272): the state action (*Start* / *Stop*) and *Open* (a CAN bus) or *History* (a peer's
  mapping) on the row; *Restart*, *Edit*, *Save as default* / *Back to default* and, set
  apart, *Delete* (CAN buses) in the row's *More* menu, by mouse or keyboard. A list isn't
  refreshed while a menu is open, and a row's buttons stay on one line from 1100 px.
  *+ Add CAN bus* is now *Add CAN bus*.
- The CAN bus form's and the bus page's choice between listening and taking part is
  labelled *Listen or take part* (Turkish *Dinle ya da hatta katıl*); *On the bus* stays
  the header's bus state. Turkish: the CAN FD data phase is "veri evresi" and arbitration
  "tahkim" throughout.
- **The documentation site** (#273) groups its start pages and navigation by what the
  reader wants to do (get started, install, use, integrate, secure and run, packaging);
  the overview and the reference of CAN and of MQTT / Modbus say which is which.
  `docs/PRIVACY.md` is English only and the Turkish text is `docs/tr/PRIVACY.md` (old
  `#türkçe` links on the site go there) (#278). The Turkish web UI's help texts and the
  Turkish winget manifest name the Turkish guides.
- **The .deb / .rpm install every documentation page**: under `/usr/share/doc/ser2netweb/`
  the topic guides (`CAN.md`, `DOCKER.md`, …) and `maintainers/` join the guide and the use
  cases, with the Turkish twins of all of them in `tr/`, laid out as in `docs/` so the links
  between the pages work offline (88 pages, 1.7 MB; no screenshots).
- Turkish: "mode" is "mod" throughout the web UI and the guide (was "kip" in places) (#283).
- **Going back to 3.10.0:** nothing in the configuration or the data changed.

### Fixed
- **Account commands across a clock step** (#269): a command handed to the running
  instance (`--set-password`, `--sign-out-all`, …) was answered "expired" when the wall
  clock stepped back a little between the command and the instance (an NTP correction;
  Windows' precise clock on Python 3.13+). A request up to 30 s from the future is fresh.
- **CAN: requests right after a database upload** (#276): starting the rest-bus
  simulation, setting its values, its node list, the message list, sending by signal
  values, decoding a frame and a capture with a signal trigger were answered as if no
  database were attached while the bus was still reading the file. They wait until it has
  been read (10 s at most); the simulation's *Stop* and *Reset* and the plots never wait.
  An upload answers once the running bus has read the file.
- **CAN pages: a click in a list that redraws itself** (#277) — timelines, captures,
  replays, tool jobs, recordings, periodic frames, the lending commands, the simulation's
  nodes — was lost when the list redrew between press and release (also with *Space* held
  on the button); selected text in it stays, and the keyboard focus stays on its button.
- **CAN over MQTT: commands right after a database upload** (#280): an MQTT command or a
  Sparkplug B DCMD that names a message, sent right after a database upload, an attach or the
  bus's start, was refused as if no database were attached. It waits up to 10 s for the
  databases to be read; commands that come after it wait behind it and go out in the order
  they came, without holding up the server when the reading ends. A command too large to be
  read is refused at once, and one still waiting when the bridge restarts is told why.
- **CAN: deleting a database right after attaching it** (#281): a `DELETE` of a database file
  right after an attach by `PATCH` removed the file while the bus was reading it (on Windows
  the delete or the reading could fail). It waits for the reading (10 s at most, plus 2 s
  while another program holds the file), keeps a file attached again meanwhile, and answers
  `save_failed` instead of a bare error when the file can't be deleted.
- **CAN: end-to-end (E2E) rules** changed while a bus reads its databases again were built
  from the previous databases until the next reading; they are built from the new ones
  (#282).
- **CAN: a Sparkplug B bridge started while the bus read its databases** could stay without
  devices until the next reading.
- Documentation: `docs/CAN.md`'s contents list names every section and its Recording REST
  paths carry `/api/v1`; the monitoring guide names *Settings → REST API token → More
  tokens*; the packaging notes say the recipes build the current release.

## [3.10.0] — 2026-12-22
### Added
- **A website for first-time users** (#263, [haliskilic.github.io/ser2netweb](https://haliskilic.github.io/ser2netweb/)):
  what ser2netweb does on one screen, a platform picker with the install command, the first
  run, use cases, how it compares with the classic ser2net and similar tools, its limits and
  an FAQ, in English and Turkish. For search engines and AI assistants: a title and
  description per page, one schema.org entity, canonical and hreflang links, a sitemap with
  `lastmod`, `/llms.txt` and `/llms-full.txt`, a Markdown copy of every page, IndexNow after
  each deploy, and Search Console / Bing verification tags set in `website/site.json`.
- **Use cases** (#264, [docs/use-cases](docs/use-cases/index.md)): five set-ups from the
  prerequisites to a check that they work, in English and Turkish — share a USB serial
  device, RFC 2217 for virtual COM ports, a Modbus gateway with MQTT, a console server, CAN
  over Ethernet.
- **Dashboard: a summary strip** above the mappings (#265): running, stopped, with a
  problem, with an alert, with clients, and the CAN buses running with their raised alerts;
  each count filters the list (a row counts where its filter shows it: a problem first,
  then running or stopped). The state filter gains *With clients* and *With alerts*.
- **Mapping form: a section index** on wide screens, and each folded section says how many
  of its settings differ from a new mapping's ("2 changed") (#265).
- **CAN signal plots: a crosshair** with the value and its time, by pointer and by keyboard
  (← → Home End, Escape; a slider for screen readers); it stays on the same sample as new
  values arrive, and the plots follow the theme (#265).
- Settings → *Notifications*: an *All* box per area (#265).

### Changed
- **The user guide is a set of topic pages** (#264): `docs/user-guide/` and
  `docs/tr/kilavuz/`, 23 pages each with the same structure. `docs/GUIDE.md` and
  `docs/tr/REHBER.md` are now their index, and every old link to a heading of the one-page
  guide lands on its new page, on GitHub and on the site. The help links in the web UI and
  in the update instructions point to the topic pages.
- **Packages install the guide as in `docs/`** (#264): under `/usr/share/doc/ser2netweb/`
  the topic pages (`user-guide/`, `tr/kilavuz/`) and the use cases (`use-cases/`,
  `tr/use-cases/`); the Turkish index moved from `REHBER.md` to `tr/REHBER.md`.
- **README** (#263): `README.md` is a short English entry point that links to the site;
  the Turkish README is `README.tr.md`. PyPI's *Homepage* and *Documentation* point to the
  site.
- **The web UI is easier to read** (#265): 15 px base text (nothing smaller than 12 px),
  tabular figures, four button roles (danger buttons such as *Delete* are red at rest),
  state chips with a symbol and the word, one focus ring, stronger field borders. Device
  paths and addresses are one-line chips cut at their start, with the full text on hover.
- **Dashboard rows** (#265): *Start/Stop*, *Console*, *History* and a *More* menu
  (*Restart*, *Bootloader*, *Edit*, *Copy*, *Save as default* / *Back to default*,
  *Delete*), on one line from 1100 px; an open *More* menu holds the table's refresh for
  15 s at most. The LAN cluster panel folds away, remembered per browser and not refreshed
  while folded; its peer rows show paths as chips. A dashboard left open across an upgrade
  reloads itself.
- **Mapping form** (#265): the essentials first, the advanced settings in folded sections,
  short help under the fields, and the action buttons kept in view at the bottom from
  721 px (a focused field is never left under them). Field names and form posts are
  unchanged, so older cluster peers still edit mappings here.
- CAN bus page: the tabs in four groups (*Live*, *Record*, *Sending*, *Setup*) (#265).
- Settings → *Notifications*: the 32 events grouped by area, with their explanations as
  hints; the form's hints are short sentences with one pattern ("Empty: …", "0: …") (#265).
- *Add mapping* no longer starts with "+". The screenshots show 3.10.0.
- **Going back to 3.9.0:** nothing in the configuration or the data changed; the cluster
  panel's folded state is kept in the browser only.

### Fixed
- Dashboard: a row action answered after the table's refresh (every 2 s while it changes:
  clients connected, a copy just made) showed nothing — neither what it did (*Copied as …*)
  nor why it failed — and a renewed CSRF token in that answer was not taken.

## [3.9.0] — 2026-12-21
### Added
- **Change history: a mapping's bootloader is part of the mapping** (#257). Its board
  settings and default environment show under it in a comparison (`bootloader.type`,
  `bootloader.options.…`, `bootloader.default.…`; the secrets as one masked value), and a
  version that changed only them is in the mapping's own history ("its bootloader
  changed"). An admin's *Restore as it was* puts them back too, each on its own and saved at
  once: never with the version's secrets (the current ones stay; those the version had set
  that are empty now are named), a default environment checked as when it is saved (left,
  with the reason, when it no longer fits), a webhook reset without its URLs back as none.
  An operator's restore leaves the bootloader as it is and the page says so; viewers see
  nothing of a mapping's bootloader. REST (feature `change-history-bootloader`):
  `only_bootloader` in `GET /config/versions`, `bootloader.*` fields in `GET /config/diff`,
  `bootloader` and `bootloader_*` in `POST /config/restore`.
- **Mappings export and import carry each mapping's bootloader** (#258): the export holds
  its board settings (never the secret fields), its default environment and the profiles
  those name. An admin's import of an export, a config.json or a backup's *Only its
  mappings* takes the file's bootloaders as they are under each mapping's id — a mapping
  the file has none for gets none, as *Restore as it was* does —, while a file that says
  nothing about bootloaders (an older export) leaves them as they are. An updated mapping
  keeps its own secret fields, an existing profile of the same name is never overwritten,
  and a part of the file that can't be used leaves what is stored. The preview shows each
  mapping's bootloader after the import and the secret fields still to fill in; an
  operator's import leaves the bootloaders as they are. REST: `POST /api/v1/import` takes
  them with an admin token; each row has `bootloader` (`type`, `profile`, `from`,
  `left_out`, `changed`, `secrets_missing`), the answer `bootloaders` and
  `bootloaders_left_out` (feature `import-bootloader`).
- **Keep a configuration version** (#259): an admin keeps a version for good with a note
  (Change history: *Keep…* on its row, *Edit note…*, *Stop keeping*; `PUT` / `DELETE
  /api/v1/config/versions/{version}/keep`). A kept version is never deleted by the limit of
  50 backups or by *Retention* and doesn't count toward them; at most 10 are kept. Everyone
  who sees the versions sees the mark and the note, operators and admins also who kept it
  and when. Audited as `config_version_keep` / `config_version_release`; feature
  `config-keep`, `kept` in `GET /config/versions`.

### Changed
- Settings → *Configuration backups* marks the kept versions: a kept one can't be deleted
  until it is no longer kept, *Delete all backups* leaves the kept ones, and *Remove it from
  the backups* also takes a deleted account's name out of who kept a version. While
  `backups/kept.json` can't be read, no configuration backup is pruned or deleted (admins
  are told on both pages; `GET /config/versions` answers `"kept_unreadable": true`), so the
  backups grow until it is fixed or removed. Starting or stopping a mapping right after the
  newest version was kept writes a version of its own instead of updating the kept one.
- Change history labels the `bootenv` settings section "Bootloader profiles"; it holds only
  the profiles and the reset queue.
- A version written before 3.8.0 is compared with the bootloader settings its 3.8.0 upgrade
  gave the mappings (the upgrade's own start-up save, else the bootloader use recorded
  before the next version), so the upgrade no longer shows every board as added and
  snapshots or jobs pruned later change nothing.
- The import preview lists a mapping that is unchanged except for its bootloader as
  updated; the preview and a REST dry run check the regular expressions of what the import
  would write and say when it would be refused.
- **Going back to 3.8.0 or 3.7.2:** they ignore `backups/kept.json` and prune kept versions
  like any other; they import a 3.9.0 export without its bootloaders.
- REST API 1.12.0.

### Fixed
- Change history: restoring a deleted mapping brought it back without its bootloader (type
  none); restoring an existing one left its board as it was (#257).
- Exporting mappings and importing them on another node, or restoring only a backup's
  mappings, dropped their bootloader settings and default environments (#258).
- Change history: a secret object with nothing set showed as set; a viewer was told of a
  hidden settings section with no real difference.
- An import preview made by an admin and applied after the account lost the admin role
  imported CAN buses (and now would have imported bootloaders).
- Restoring a configuration backup of this node written before 3.8.0 (whole, or only its
  mappings) gave the mappings' bootloaders from every trace in the data folder, of any
  date; it now gives them as their upgrade to 3.8 did, as Change history shows that version
  (a kept version notes it with its mark, so it stays so after the upgrade's save is gone).
- A configuration backups folder that can't be listed for a moment emptied
  `backups/authors.json`; a deeply nested `authors.json` or backup file broke a save, the
  Settings page or a backup restore.
- Tests: a CAN Sparkplug test took a late report for the answer to a refused command.

## [3.8.0] — 2026-12-20
### Added
- **Bootloader environment (Preview): each mapping has its own bootloader settings** (#251,
  #252). Mapping → Edit → **Bootloader** (admins): *none*, *U-Boot* or *other* (another
  bootloader or a device's command line), the default environment (a profile of that type,
  this board's values, the mode, the RAM address, the expected serial# and ethaddr) and how
  the board is reached: prompt, autoboot stop, a reset by command, DTR/RTS pulse or a one- or
  two-step PDU webhook, pacing, Linux login, another bootloader's commands. Secrets are never
  shown in the page, only whether one is set; they can be replaced or removed. These settings
  are saved at once when the mapping is applied (a new one too), not as part of its live and
  default settings; a refusal opens the form again with the reason at its field. Operators
  and the *Bootloader: apply* token scope read them without secrets. Changing the type drops
  a default environment of the other type unless one of the new type is chosen; settings this
  version can't read open with what it can, and saving repairs them (a stored secret that is
  no text is cleared). REST:
  `GET`/`PUT /api/v1/mappings/{id}/bootloader` (feature `bootloader-board`; a PUT that sends
  an older `rev` gets 409 `changed`, so a change made elsewhere isn't silently overwritten).
- **The mappings table shows each mapping's bootloader** to operators and admins (#252): its
  type, its board's state against the default environment (*same as default*, *differs from
  default*, *not read yet*, *no default*, *problem*; *not stored* while a job left the board's
  RAM environment unsaved) and a **Bootloader** button that opens the console with the
  bootloader pane. A mapping without a bootloader shows none of it, and its console has no
  *Bootloader…* button. `GET /api/v1/bootenv/rows` gives every mapping's type, state and
  unsaved-changes mark at once; `/bootenv/mappings` and `/bootenv/defaults` gain
  `bootloader`, profile views `legacy_board`.
- **CAN bus page: a Log tab** (#253): the bus's own log (`logs/can/<id>.log`: starts and
  stops, settings applied live, its services' clients, lending, errors), newest first, its
  last 1000 lines, refreshed every 5 s while the tab is shown; for every role that sees the
  bus page.
- **Copying a mapping copies its bootloader settings** and its default environment's profile,
  mode and RAM address — not its values and the board's identity, and not its reset webhook:
  the copy's webhook URLs and header line are left out and its webhook reset is *none* until
  an admin gives it its own outlet, so a copy never switches the original board's power.

### Changed
- **Saving only a mapping's bootloader settings no longer restarts the mapping**: when an edit
  changes only the form's Bootloader part, Apply saves just those settings, so its clients
  stay connected and a bootloader job on it goes on. Any other change, and "Apply and save as
  default", applies the mapping as before (#251).
- **Bootloader jobs take the connection settings from the mapping, not from the applied
  profile** (#251): applying a profile no longer resets a board with that profile's reset. A
  profile says what to write (its variables and parameters, method, RAM address, protected and
  volatile variables, save, check after a reset); a 3.7 profile's own connection settings stay
  in config.json unused, and editing the profile keeps them. A mapping without a bootloader
  refuses every job (409 `no_bootloader`); a profile of the other type than the mapping's
  bootloader is refused, also as a default environment.
- **Upgrading: the first start gives each mapping its bootloader settings** (config.json's
  `bootenv.boards`): a mapping with a default environment gets that profile's settings; one
  whose bootloader was used before (snapshots, an unsaved-changes mark, a kept power-on request
  or a bootloader job) gets U-Boot with the built-in settings; the others get none. The file is
  saved once (the previous one goes to backups/), with a log note per mapping and the audit
  record `bootenv_board_migrated`; restoring or reloading a 3.7 config.json, or changing an
  account from the command line, moves them the same way. Check them at mapping → Edit →
  Bootloader. **Going back to 3.7.2** works: it ignores these settings (never shows or serves
  them) and runs from the profiles' own, as before; its first save drops them, and the next
  3.8.0 start rebuilds them from the profiles — so bootloader settings changed in 3.8.0 are
  lost after a downgrade.
- **The Bootloader page is gone: its parts are in Settings and in the console's bootloader
  pane** (#252). *Settings → Bootloader profiles* (operators read, admins edit; viewers don't
  see it) has the profiles, *Several boards…* on each profile, the reset queue, the power-on
  requests still waiting and the power-on store's alarm. A mapping console's *Bootloader…*
  pane gets *Snapshots* (the board's: view, compare with another of its snapshots, the
  default environment or another board's latest or chosen one, save as a profile, delete) and
  *Jobs* (the board's or every board's: details, transcript, stop), and shows the default
  environment's values. The *Bootloader* link leaves the top bar; `/bootenv` leads to
  Settings → Bootloader profiles.
- **A console that can't type to the device** (read-only, a Modbus gateway, a serial↔serial
  bridge) opens the bootloader pane with the board's stored snapshots, comparisons and jobs,
  which had no place in the UI there before (#252).
- **A simpler mapping row: Console and History** (#253). *Monitor* is now **Console**; the
  row's *Log* and *Trace* buttons became tabs of **History**: *Traffic history*, *Log* (every
  role) and *Trace files* (operators, as before). The tabs load when first shown (one that
  failed is tried again when chosen) and the arrow keys move between them. The fragments
  `/api/mappings/{id}/log` and `/traces` answer as before.
- **The top bar's History is now "All history"**, as is the page it opens, and a line's
  history page has an **← All history** link back to it (#253).
- Turkish: the mapping's log is "Günlük", the trace files tab "Dosyaya kayıt", the console
  "Konsol" (was "İzle").
- REST API 1.11.0.
- Tests: a weekly CI job runs the whole suite three times in a row on Linux and Windows
  (Python 3.10 and 3.14) to catch tests that fail only now and then (#254); the test races
  it and this release's work found are fixed.

### Fixed
- **CAN bus page: the History tab's Sessions and Events can be shown again.** Since 3.6.0,
  choosing any tab of the bus page hid them, and choosing Sessions or Events hid the History
  tab itself.
- Bootloader: applying a text with `save_as_profile` on top of a profile that doesn't exist
  answers 404 instead of a server error; a text saved as a profile takes the mapping's
  bootloader type.

## [3.7.2] — 2026-12-19
### Changed
- **Tests: about 860 new tests in 117 files; the suite covers 98.8% of the lines** (#246,
  #247, #248). `tests/run_all.py -j N` runs test files side by side (CI four at a time);
  the CI coverage floor is now 95% of the lines (was 87%). The bugs below were found by
  this work; each has a regression test.

### Fixed
- **Python 3.10/3.11: a stop could hang** when a background loop (the history archive, the
  update check or rollout, power-on retries, the reset queue, port-on-demand) was woken
  just before it was cancelled (`asyncio.wait_for` lost the cancellation; the new
  `ser2netweb/asyncwait.py` keeps it).
- **A config.json that is not a JSON object stops the start.** A file holding `[]`,
  `null`, `0`, `false` or a list of pairs was loaded at start-up as an empty configuration
  (no accounts, no mappings) and could be saved over the original; start-up and the account
  commands now refuse it with one line, as a reload does, and leave the file as it is.
- **ser2net import: a NUL character in a listen port no longer fails the import.** The REST
  API and Settings import answered HTTP 500; the connection is now skipped with the usual
  "is not a port number" warning.
- **ser2net.yaml import reads quotes and escapes correctly.** `''` inside a single-quoted
  value in a `{…}` or `[…]` collection (e.g. `options: {banner: 'Port''s #1'}`) was
  refused, and a quoted list item holding `\"` followed by `": "` was misread as a key. An
  escape of no character (`\U` past 10FFFF, `\u` of half a UTF-16 pair) answered HTTP 500;
  it is kept as written, as other unknown escapes are.
- **Traffic history: a damaged block length** in a segment left open by a crash no longer
  cuts off every whole block after it at the next start; verify reports the damage.
- **Traffic history: a wall-clock step** is recorded even when the disk write before it
  fails.
- **Traffic history: session ids** that go round after the last one start again at 1,
  never reaching the id reserved for unattributed traffic or repeating one.
- **Replay of a TLS mapping whose certificate or key can't be read** is refused with the
  file's problem instead of answering HTTP 500.
- **Console sequences: an error pattern with a lookahead** (such as `panic(?=:)`) now fails
  the run when the text the lookahead needs arrives in a later read from the device; it
  was missed before.
- **Console sequences: the "can't be sent in the encoding" error** now names the right
  character when it is on the second or a later line of a send step.
- **Content alerts: a hex rule whose bytes can overlap themselves** (such as `00 00`) no
  longer loses a match that is split across two reads when one read holds more matches
  than are sampled.
- **Content alerts: new regular-expression rules that can't be tested are refused.** When
  the process that tests them could not be started, saving the mapping saved the rules
  untested; it now answers with a clear message.
- **Bootloader environment: a pull whose `?wait=` is refused (400) no longer starts the
  job anyway** (REST `POST …/bootenv/pull`, `GET …/bootenv` and the Bootloader page).
- **Bootloader environment: applying a profile that doesn't exist names that profile**
  instead of answering "this mapping has no default environment" when its name contains
  "default".
- **CAN replay uploads that can't be read answered 500.** An unknown format, a .gz with
  broken compressed data or a CSV with rows cut short now get 400 with the reason, and the
  upload is deleted. A .gz cut short after the start check ends the replay as bad-request
  with the reason.
- **A CSV CAN log row cut before its time or id cell stopped the reading.** It is skipped
  and counted like other broken rows.
- **pcap / pcapng files gave frames with impossible 11-bit identifiers (past 7FF).** Such
  packets are skipped and counted.
- **Sending a CAN signal value with no finite raw value failed with an internal error**
  (for example 1e308 on a scaled signal, a value past a 32-bit float, or a huge integer
  from JSON); it is now a bad-value answer.
- **A DBC file with a NaN/infinite scale or offset, or a cycle time past 2³¹ ms, was
  refused as a whole.** Those values are left out with a warning naming the line.
- **A CAN trace file, BLF file or flight-recorder export whose final write failed was left
  open** (on Windows it could not be deleted or pruned). It is closed all the same.
- **Frames a paused CAN recording missed were counted but not noted in its file.** The note
  written when it resumes now includes them.
- **A CAN replay stopped while it counted its frames showed the part counted as the whole
  file**, and nobody as the one who stopped it. The frame count and duration are now
  unknown and who stopped it is shown.
- **Kvaser status source on the first fallback poll.** A Kvaser adapter used through
  python-can whose status thread can't open a CANlib handle of its own now reports
  "write-handle" as its status source from that first poll on.
- **A Fleet updates request ends by its deadline on every system.** A node that stopped
  answering mid-answer held the request until its read timed out: on Windows, and
  everywhere when the node closes the connection with its answer (HTTP/1.0,
  `Connection: close`, some reverse proxies). The same answers also lost the
  traffic-history download's longer read timeout and its stop.
- **A pip update no longer keeps an incomplete way back.** On Python 3.12 and later, a file
  of the running version that had been deleted since pip installed it was silently left
  out of the copy kept for going back; the update is now refused, as on older Pythons.
- **An update source whose JSON is nested too deeply no longer stops the update check**
  (Python 3.10–3.13): its manifest or GitHub answer is reported as unreadable and the next
  source is asked.
- **Cluster update relay: a download a peer cut off before its announced length is
  reported as failed** instead of as complete (the size and SHA-256 checks already kept
  such a file from being installed).
- **The cluster relay no longer leaks file handles** when a folder stands in place of a
  relayed file or its manifest; a peer asking for such a file gets 404 instead of an error.

## [3.7.1] — 2026-12-16
### Fixed
- **Settings page HTTP 500 after deleting all mappings** (#241). Moved the `since` and
  `chain` Jinja macros in `ser2netweb/web/templates/settings.html` outside `{% if hv.lines %}`
  so **Settings → Traffic history** renders cleanly when no active mappings or CAN buses
  remain while deleted lines' traffic history is still on disk. Added a regression test and
  an AST-based template macro-scope check across all templates.

## [3.7.0] — 2026-12-16
### Added
- **Centralized Syslog (RFC 5424) streaming** (#235). Forward audit records (`audit`),
  operational and content-watch alerts (`alerts`, active even when webhook/e-mail
  notifications are off), and service log lines (`system`) to any SIEM or collector
  (rsyslog, syslog-ng, Graylog, Splunk, Vector) over UDP (RFC 5426), TCP (RFC 6587
  octet-counting or newline framing), or TLS 1.2+ (RFC 5425, certificate & hostname
  verification on by default, optional custom CA file). Delivery runs on a non-blocking
  bounded background queue with reconnect backoff, live reload (`SIGHUP` / `--reload`),
  optional personal-data masking (`mask_personal_data`: IPv4 `/24`, IPv6 `/48`, no
  usernames or traffic excerpts), an admin UI panel (**Settings → Syslog (RFC 5424)**) with
  one-click test delivery, and `ser2net_syslog_*` Prometheus metrics when enabled.
- **Official Prometheus & Grafana monitoring templates and guide** (#236). Ready-to-import
  Grafana 10/11/12 dashboard (`packaging/monitoring/grafana-dashboard.json` — 28 panels
  covering process health, serial bridges, Modbus & MQTT, CAN buses, traffic history,
  archive sync, and Syslog), 16 Prometheus alerting rules
  (`packaging/monitoring/prometheus-alerts.yml`), copy-paste scrape configuration
  (`packaging/monitoring/prometheus-scrape.yml`), and the
  [Monitoring & Syslog](docs/MONITORING.md) guide, validated automatically against
  `METRIC_INFO`.
- **Project website screenshot gallery and architecture overview** (#237). Enriched the
  bilingual static site (`https://haliskilic.github.io/ser2netweb/`, English and Turkish)
  with a 6-screen interactive interface tour (with progressive `<dialog>` lightbox zoom
  and zero-JS fallback), a 3-stage architecture overview, and a Monitoring & Syslog feature
  card while preserving zero external requests and strict Content Security Policy.

### Changed
- **Docker base image and dependency updates** (#231, #234). Applied Debian base OS
  security upgrades (`apt-get upgrade`) during Docker image builds and refreshed locked
  Python dependencies, offline wheels, and GitHub Actions workflows.

### Fixed
- **CAN adapter lending tick serialization** (#234). Serialized background idle/deadline
  checks in `ser2netweb/can/lend.py` under `self._lock` so concurrent timeout/release
  operations cannot race on shared lease state, and stabilized Windows Python 3.10
  Proactor teardown and openSUSE package smoke tests.

## [3.6.1] — 2026-12-15
### Added
- **Project website and documentation site** (#220). Bilingual landing page (English and
  Turkish) and searchable MkDocs Material documentation at
  `https://haliskilic.github.io/ser2netweb/`, published together with the signed APT and
  DNF / zypper package repositories. Documentation-only updates on `main` mirror and verify
  the live signed repositories without re-signing or replacing them.
- **Content alerts in the traffic history** (#227). Each match of a mapping's content rule
  is now also a `content-match` event in the line's history, at the time of the traffic it
  matched: the rule, its place, the kind of match and the direction, no excerpt (viewers see
  line events). At most 10 per rule in 10 s of traffic (what a rule had more is recorded
  as `held back` when its 10 s are over) and 60 a minute per line; a rule switched off is a
  `content-rule-off` event. They are in the History tab, its filters and every download.
- **An allow list for folder archive destinations** (#228). `history.archive.allowed_folders`
  in `config.json`, or `SER2NETWEB_ARCHIVE_FOLDERS` (folders separated by `:`, on Windows
  `;`; it wins when set), names the folders a folder destination may write into, and what
  is inside them. Paths are compared resolved (symbolic links, junctions, `..`, letter case
  on Windows, `\\?\` and UNC paths). Neither the web UI nor the REST API changes it; a
  destination outside it is refused when it is saved or tested, and a round of one that a
  change of the list left outside fails, each with the reason. Without it any folder is
  taken, as in 3.6.0.

### Changed
- **Repository layout and shorter READMEs** (#209). Tool settings (`ruff`, `mypy`,
  `coverage`) live in `pyproject.toml`; requirements files sit in `requirements/` (keeping
  `requirements.txt` at the root); standalone, systemd, Docker and Linux packaging assets
  live under `packaging/`; helper scripts are split into `tools/build/`, `tools/release/`
  and `tools/dev/`; maintainer guides sit in `docs/maintainers/`; tests are grouped by area
  under `tests/`. The English and Turkish READMEs are shorter with a screenshot gallery and
  a bilingual documentation index (`docs/README.md`).
- **SFTP and SMB archive extras in Homebrew and distribution recipes** (#229). The Homebrew
  formula now includes pure-Python `asyncssh` (SFTP with passwords, unencrypted OpenSSH keys
  and PEM/PKCS#8 keys) and `smbprotocol` + `pyspnego` (SMB), leaving out `bcrypt`
  (passphrase-protected OpenSSH keys: building its Rust extension from PyPI's sdist needs
  Rust and build-time network access). The distribution recipes (`debian`, `fedora`,
  `opensuse`, `arch`, `alpine`, `nix`, `gentoo`, `freebsd`, `macports`, `conda-forge`) offer
  `asyncssh`, `bcrypt` and `smbprotocol` where packaged and omit unavailable ones from
  `distro.json` so missing-package hints say accurately when a distribution has no package.

### Fixed
- **Heavy traffic-history work no longer slows the bridges and the web UI** (#226). Downloads,
  searches and other reads, archive files, other nodes' calls and replays share one CPU
  budget: one of them at a time where Python has the GIL, every running call with an equal
  share (no kind starved), an archive file for a destination about to lose records
  (`archive_behind`) before all of them, and each gives way while the event loop is late. In
  the tests' combined load (12 recording lines, archive rounds, downloads, searches, cluster
  reads and a replay at once) `/healthz` answered in a median of about 50 ms (at most about
  80 ms) instead of 210–230 ms (at most 500–550 ms), the bridges kept up with their clients
  again, and searches, cluster reads and the replay got two to four times more done while
  at-risk archive rounds moved nearly twice as much data with fewer dropped records.
- **The History tab answers in the page's language** (#225). Its refusals (busy, a filter
  that is not one, a BLF range too long or BLF without python-can, the traffic for
  operators and admins only, another node's errors) came in English in the Turkish UI, as
  did BLF without python-can when an archive destination is saved, and an events page refused
  as busy said "That did not work (HTTP 429)"; the download formats in the History tab and
  in the archive destinations' form are titled in it too. The REST API stays English.
- **A history the system can't delete says what failed** (#225): the 409 of
  `DELETE /api/v1/history/{key}` (and the History tab's *Delete*) no longer carries the
  system's error text with the file's path; the log has it.
- **A replay ended by the history says why** (#225): "history trimmed / cleared / deleted"
  are said in words in the replay list and named in the OpenAPI description of `why`, with
  the other reasons it left out.
- **OpenAPI** (#225): the history download lists its 501; the other nodes' history calls
  (`/history/nodes/{node}/{key}/...`) list their query parameters and their 413, 501 and 502
  answers (new responses `ReplyTooLarge`, `Unavailable`, `BadGateway`).
- **`ser2netweb --help` names the `history verify`, `history export` and `backup decrypt`
  commands** (#225), each with its own `--help`.
- **The Bootloader page names the mappings** whose default environment a profile is
  ("default of PLC-1", not the mapping's id) (#225); the profile's REST answer has
  `used_by_names` next to `used_by`.
- **An archive destination's count of records dropped before it got them survives a
  restart** (#225): it is kept, with up to which record of each line it went, in
  `data/history/archive-missed.json`, so a restart neither counts nor says (log,
  *archive_behind*) the same records again. Its warning on the archive page stays until an
  admin presses *Acknowledge* (audited as `archive_missed_ack`; `POST
  /api/v1/history/archive/{id}/acknowledge`, an admin's web session only, as the other
  changes); the count stays in the status (`missed`, new `missed_acknowledged`) and the
  metric, and the next drop shows the warning again.
- **Hardening from code scanning** (#225): the bootloader guide link takes only a web page
  (http:// or https://, or this site's own path) as the browser reads it, nothing with a
  control character; the History tab's download address is built on this site with every
  value encoded; a replay's free-port probe binds the loopback, not every address; the test
  FTPS/WebDAV servers require TLS 1.2 or later.
- **Tests:** `tests/updates/test_update_follow.py` waits for the adopted update's line instead of
  sleeping (a race on Python 3.15) (#225).

## [3.6.0] — 2026-12-14
**Traffic history.** Every mapping and CAN bus now keeps a circular history of who connected,
when and from where, what went to the device and what came back, and what happened on the
line, in a store of a size per line with a hash chain (#191): a History tab with filters,
search, Modbus decoded (#193) and downloads (text, CSV, JSON Lines, pcapng, candump, ASC, TRC,
BLF, raw), across the LAN cluster and the fleet (#204), sent on to archive destinations
(#197), and played back: a serial line's as a virtual device, a CAN bus's to the bus (#205).
Also new: the change history of the configuration with a restore of one mapping or CAN bus
(#192), alerts on traffic content (#194), console commands, sequences and XMODEM / YMODEM
(#199), the bootloader environment of U-Boot boards as a preview (#201, #221), and Python
3.15 (#195).

**Upgrading from 3.3.x / 3.4.x / 3.5.x:**
- **The traffic history is on** for every mapping and CAN bus after the upgrade, the
  existing ones too: each line keeps up to 100 MB in `data/history/`. *Settings → Traffic
  history* adds the sizes up against the disk's free space and warns when they don't fit;
  an admin changes the default or a line's size, or turns a line's history off, there. An
  admin sees a one-time notice on the dashboard saying so. The history holds client
  addresses, user names and, for operators and admins, the traffic itself, passwords typed to
  a device included: see [`docs/PRIVACY.md`](docs/PRIVACY.md). `config.json` gets no
  `history` section until a history setting is changed.
- **Going back to 3.5 or older** leaves `data/history/` as it is and drops the `history`
  section of `config.json` at its first save (the newest backup keeps it); tokens with the
  scope *History: read* stop working there. A token with several scopes keeps, on 3.5, only
  the fleet scope it has (the legacy `scope` field, which 3.6 still writes: the narrowest
  one; fleet monitoring goes on), one without a fleet scope stops working there - none gets
  more than it had. Coming back up to 3.6 after such a save starts the history settings
  afresh: every line records again with the default size, **also a line an admin had turned
  off**, until it is turned off again (said in `docs/PRIVACY.md` too). 3.5 counts the new
  folders (`history/`, `jobs/`, `bootenv/`, `transfers/`) as files it didn't put there and
  leaves the data folder's permissions as 3.6 set them (private to the account).
- **The REST API** answers 3.3's, 3.4's and 3.5's requests as before, with new fields only
  (checked with a script written for 3.3: token sign-in, mapping create / read / change /
  delete, start, stop, status, send, CAN buses). Tokens with a scope get `scopes` next to
  their `scope` in `config.json`. Existing notification targets get none of the new events
  (*Traffic content matched*, the history's and the archive's) until they are ticked, but
  *Board may be powered off* (a two-step webhook reset's power-on request failed), which also
  goes where *Serial device lost* is ticked. From
  3.3.x, 3.4.0's note applies too: a change made through the REST API is live until saved as
  default.
- **A cluster with 3.5 nodes** works as before (list, edit, start and stop each other's
  mappings); a 3.5 node's lines say "History needs 3.6 on <node>".
- **Bootloader environment is a preview** (marked on its pages, `preview` in `GET
  /api/v1/info`): tested on U-Boot in QEMU and a simulator, not yet on real boards. It does
  nothing until used, and resets a board by itself only once an admin has set a profile's
  reset.
- **New optional packages** for the archive destinations over SFTP and SMB: a pip or pipx
  install adds them with `"ser2netweb[sftp]"` / `"ser2netweb[smb]"` (or `[all]`); the
  executables, the Docker image and the packages built from them (.deb, .rpm, snap, AUR's
  ser2netweb-bin, Scoop, winget, Chocolatey) carry them; the Homebrew formula and the
  distributions' recipes don't yet (the page says what to install). Folder, FTPS, WebDAV and
  S3 destinations need nothing more.
- **A stop may take up to 3 minutes** while a bootloader job waits for `saveenv` or a
  board's power-on requests are unanswered: the systemd units, Docker compose, the snap, the
  OpenRC scripts and the Homebrew service allow 180 s now. An existing compose file, `docker
  run` or a unit override keeps its own limit until changed.

### Added
- **Traffic history** (#191, [guide](docs/user-guide/traffic-history.md)): every mapping and CAN
  bus records its sessions (who, how they acted, from where, when, how much, why they ended),
  its traffic as it went, in ms with the session that sent it, and its line events (the port
  opened or failed, a setting changed and by whom, a client refused or kicked, a live change,
  a start or stop) in `data/history/<line>/`, a circular store of segments up to the line's
  size (100 MB by default), never filling the data disk past its floor. Each segment is
  chained to the one before it with SHA-256 and every hour the chain heads go to
  `anchors.log` (the audit log keeps the hash of its newest line), so a changed, added or
  removed segment shows (daily check, `ser2netweb history verify`, offline too). Writing
  never holds up a bridge: the capture points hand the traffic over in batches, and a history
  that can't be written (a full disk, a write error) pauses, notified as *history_paused*,
  while the line goes on.
- **Traffic history: the History tab** (#191, [guide](docs/user-guide/traffic-history.md)): a
  mapping's row in the dashboard (**History**), a CAN bus's page (the **History** tab) and
  `/history/<line>` show the line's sessions (who, from where, when, how long, how much, why
  it ended) and its events: the time in ms (local or UTC), the session, the direction, the
  length and the bytes as hex, text (the mapping's console encoding) or both; line events and
  gaps stand out. Filters: a time range, jump to a time, a session, a direction, the kind of
  event, a text or hex search in the traffic, a CAN id and mask; pages of 500 older and newer,
  and **Follow** for new events. The header shows the size used of the limit, how far back
  it reaches, the hash chain (**Verify**: verified, or broken at segment N) and whether it
  records. A page reads at most 3 s and goes on from there; a user's newer page of a line
  ends the older one, and a page ends when the browser goes away. **Follow** jumps to the
  newest events on a line busier than it can show, and says about how many it left out.
  Next to a user's name is how it acted (local account, LDAP, SSO, no sign-in, API token, or
  a cluster node and the node it came through), so a name that only reads like another is
  told apart. Viewers see the sessions, the line events and how much went each way, never
  the traffic.
- **Traffic history: downloads** (#191): the Events view's range and filters as text (the
  trace format with ms, the UTC offset, the session and its address), CSV, JSON Lines,
  pcapng (one interface per line, the direction and ns time stamps, the session and the
  line's events in packet comments; CAN frames as SocketCAN), candump, ASC, TRC and BLF for
  a CAN bus, a raw archive (the segments as stored, which `ser2netweb history verify`
  checks offline) or the session list alone (viewers too), gzip on request; streamed, and
  each one in the audit log (`history_export`). A download keeps little in memory whatever
  its range (a BLF file, which is made whole before it is sent, up to 500 000 records, on
  the data disk). The CSV is UTF-8 with a BOM, has the CAN id as candump writes it and its
  flags, and puts a `'` before a text cell that a spreadsheet would run as a formula; text
  and JSON lines write line separators and bidi controls as `\uXXXX`. `ser2netweb history
  export <folder | zip> --format ...` writes the same files on the command line, from a
  line's folder or a raw archive.
- **Modbus in the traffic history** (#193): a Modbus gateway's frames are shown decoded next
  to their bytes in the History tab and the text export (unit, function, address, count,
  values, an exception and its name, a CRC that is wrong, a Modbus/TCP frame's transaction),
  each request paired with its response and the response time; an RTU frame a serial read
  cut in pieces is put together. Another mapping that carries Modbus RTU shows it with
  **Decode Modbus**. Display only: the history keeps the bytes as they are.
- **Settings → Traffic history** (#191, admins): the size every line keeps (100 MB by
  default), each line's own size or off, the histories of deleted mappings and CAN buses
  (kept until deleted there), and what the histories take and their sizes add up to against
  the disk, with a warning when they don't fit. The history keeps a free-space floor of its
  own above the shared one, so traces, CAN recordings and the archive keep room once the
  histories have filled the disk. A line's size and **Delete this history**
  are on its History tab too. Not in the mapping form or the mapping REST calls; every change
  is audited (`history_default`, `history_line`, `history_clear`, `history_delete`).
- **REST API for the traffic history** (#191, API 1.10.0, feature `traffic-history`):
  `GET /api/v1/history`, `.../history/{line}`, `.../sessions`, `.../events` (the filters,
  cursors in both orders, `text=1`, `modbus=1`), `.../export?format=...`, `.../verify`, and
  `GET /history/settings`; a viewer token gets no traffic, and no token changes sizes or
  deletes (`403`, an admin's token too). A token with the new scope **History: read**
  (*Settings → REST API token → More tokens*) reaches these reading calls and `GET /info`,
  nothing else: for a collector or a SIEM. The history's reads and downloads run in threads
  of their own, never holding up the bridges: at most 2 reads and 2 downloads per user and 8
  and 4 for everybody at a time (`429` beyond; one download place kept for operators and
  admins, a viewer's session lists in places of their own, all the calls of one History:
  read token 4 reads and 2 downloads in all, a client that takes less than 1 KB/s for a
  minute cut off); reading never cuts a line's blocks short.
- **Replay as a virtual device** (#205, [guide](docs/user-guide/line-history.md#replay-as-a-virtual-device)): a
  time range or a session of a mapping's history is played back on a temporary TCP port
  where ser2netweb answers as the recorded device, to try a client program or a SCADA
  configuration without the device; nothing is sent to the serial port. *Timed* sends the
  device side as recorded (speed, as fast as possible, loop); *Request/response* answers
  each recorded request with its recorded answer (a Modbus gateway's line speaks Modbus/TCP).
  The port listens as the mapping does (its address, allowed client IPs, TLS), else on
  127.0.0.1 only; it closes when idle (10 min), after its time limit (1 h, 24 h at most) or
  when the mapping or its history changes; at most 8 at a time. Operators and admins start
  them from the History tab's *Replay* box; REST API (feature `history-replay`): `POST
  /api/v1/history/m-<id>/replay`, and the replays listed and read under `/api/v1/replays`
  and stopped with `POST /api/v1/replays/{id}/stop`. Audited (`replay_start`, `replay_stop`, `replay_end`) and in the line's
  history.
- **CAN replay from the history** (#205, [CAN guide](docs/CAN.md)): a time range or a
  session of a bus's history sent to the bus again through the same replay as a recording's
  (as the user who starts it, through the bus's transmit policy and locks; paused, stepped
  and stopped on the *Replay* tab): all frames, the received ones or those ser2netweb's
  sessions sent, speed 0.01 to 1000 or as fast as possible (`asap`), loops, identifiers,
  timed by the history's steady-clock stamps; frames that never reached the bus, error
  frames and gaps are never sent. *Preview* counts what would go. *Replay from the history…*
  on the *Replay* tab, *Replay this range…* and a session's *Replay…* on the History tab;
  REST: `POST /api/v1/can/buses/{id}/replays/history` and `GET
  .../replays/history/preview` (operator tokens).
- **Traffic history across the cluster and the fleet** (#204,
  [guide](docs/user-guide/traffic-history.md#other-nodes-and-all-history)): a cluster node's line opens
  its History tab from any node (**History** in the cluster panel), with its sessions, events,
  chain check and downloads, asked with signed cluster requests that carry the acting user
  and role - the owning node applies its own rules (a viewer gets no traffic there either)
  and audits the download as `cluster-peer:<node>/<user>`. A remote node of *Fleet updates*
  shows its history only when the token kept for it has the scope *History: read* (a token
  without scopes, as 3.5 pasted them, reads none); it is told who reads, as the asking
  node's claim, for its audit log. The node a user works on applies their role too: a
  viewer there sees no traffic of another node, even where the token could read it, and
  only admins see the other nodes' addresses, versions and errors. Downloads pass through
  as they come, never held, signed piece by piece (an altered piece is never passed on) and
  kept alive through long quiet stretches; one that breaks on the way ends as a failed
  download, not a complete one; at most 8 at a time through a node, 3 per user or token. A
  node before 3.6.0 says "history needs 3.6 on <node>".
- **History overview and a session search across nodes** (#204): **History** in the top bar
  lists every line of every node (this one, the cluster's, the remote nodes): size used of
  its limit, coverage, hash chain state, the last archive upload where there is one, deleted
  lines marked; **Search the sessions** finds sessions on every node by address, user, kind
  and time range (metadata only, never the traffic).
- **Several scopes on one API token** (#204): a token with scopes may have several (*Settings
  → REST API token*: the role *Scopes*), reaching what any of them reaches; its scopes are
  changed in place without a new token (*Scopes…* on its row). The *Fleet updates* add dialog
  asks for *History: read* too when the node makes the token.
- **REST API** (1.10.0, feature `history-fleet`): `GET /api/v1/history/overview`,
  `/history/search`, `/history/nodes/{node}[/{line}[/sessions|events|export|verify]]` (another
  node's history through this one), `GET /api/v1/scoped-tokens` (an admin's token),
  `"scopes"` in `POST /api/v1/fleet/enroll` and `caller.scopes` in `GET /api/v1/info`. A
  token's scopes are changed by an admin's web session only (`PATCH
  /api/scoped-tokens/{id}`, Settings); `PATCH /api/v1/scoped-tokens/{id}` answers `403` to
  every token.
- **Metrics and notifications of the traffic history** (#191): `ser2net_history_bytes`,
  `_limit_bytes`, `_coverage_seconds`, `_recording`, `_paused`, `_chain_ok`,
  `_written_bytes_total`, `_gaps_total` and `_dropped_total` per line; the notification events
  *history_paused*, *history_gap* and *history_broken* (each line's hash chain is checked
  daily), off for every notification setting until ticked.
- **Traffic history: archive destinations** (#197,
  [guide](docs/user-guide/archives.md), admins): *Settings → Traffic history →
  Archive destinations* sends each line's history elsewhere, file after file — a folder
  (also a mounted SMB / NFS share, or on Windows a UNC path with *Authenticate as the service
  account*), SFTP (the host key pinned once an admin confirms its fingerprint; off the event
  loop; OpenSSH keys with a passphrase), FTPS (certificate checked), SMB (an account of its
  own, encrypted), WebDAV over HTTPS or S3-compatible storage (SigV4, conditional PUTs);
  plain FTP and unencrypted transfers only with *I trust this network*. Each upload begins
  where the one before ended (a watermark per destination and line, tied to the line's
  history, kept across restarts; a lost answer finishes the file in place instead of sending
  it again; a history that begins again is sent from its first record): no gap, no overlap.
  Files are compressed while they are made, capped, and never take the data disk below its
  floor; a failing line does not stop the others. Hourly, daily or when a
  segment closes, and at once when half of a line's size has not been sent or its oldest
  unsent records are about to go (also at the disk's floor); one format for
  serial / network lines and one for CAN buses, gzip, every line or chosen ones, a file name
  template (`{node}/{line}/{date}/...`, local time, `/` for folders) with a live preview.
  Files go under a temporary name first, each with a `.sha256` next to it that holds the
  line's chain head; ser2netweb never deletes or writes over a remote file. A destination
  that can't be reached is tried again with a back-off; the notifications *archive_failing*
  and *archive_behind* (a line about to drop what a destination has not got) and the
  `ser2net_archive_*` metrics tell; data dropped before it was sent is counted and said at
  once (*archive_behind*), then in the next file, and written to the history as a gap. *Test connection* writes no file (at most 6 a minute,
  audited). Credentials are never shown, answered or logged, and go only to the destination
  they were saved for (another server, port, account or folder needs them typed again);
  every change is audited. REST API:
  `GET /api/v1/history/archive` (feature `history-archive`) reads the destinations and their
  status with an admin token; changing, testing or running one is an admin's web session's
  only (`403` for every token, an admin's too), as for the history's sizes.
- **Encrypted configuration backups to an archive destination** (#197): with a backup
  passphrase set, a destination can also receive `config.json` each time it changes (without
  the session key), encrypted to the public key of a key pair the passphrase gives (scrypt,
  X25519, HKDF, AES-256-GCM): only the public key is kept, so nothing on the node or in a copy
  of its configuration decrypts a backup. Each backup is also sealed with an authentication
  key the passphrase gives, so whoever reads a destination can't make one that decrypts, and
  its header names the node, the time and the backup's number (authenticated);
  `ser2netweb backup decrypt FILE` reads one back with the passphrase alone and says which
  backup it is.
- **The extras `sftp` and `smb`** (#197): `pip install "ser2netweb[sftp]"` (asyncssh, bcrypt)
  and `"ser2netweb[smb]"` (smbprotocol), both in `[all]`; the standalone executables and the
  Docker image bundle them. A destination kind whose package is missing is shown as
  unavailable with the command that installs it.
- **Change history** (#192, [guide](docs/user-guide/change-history.md)): every version of
  `config.json` the backups keep (the newest 50) is listed with when, which release wrote it,
  who (the account and how: web UI, REST API token, cluster node, command line, SIGHUP,
  ser2netweb itself, or edited outside it) and what changed from the version before; any two
  versions, or a version and what runs now (*Live*), are compared setting by setting
  (passwords, secrets, keys and tokens masked). *Restore as it was* puts one mapping or CAN
  bus back as a version has it, as a live edit checked like any other (*Save as default*
  keeps it); accounts, tokens and secrets are never restored this way, and a restored CAN bus
  never starts sending by itself. Settings → *Change history*, a mapping's form, a CAN bus's
  page; viewers see which settings differ, not their values. REST API (feature
  `change-history`): `GET /api/v1/config/versions`, `GET /api/v1/config/diff`, `POST
  /api/v1/config/restore`. Who wrote each backup is kept in `backups/authors.json`.
- **Console commands, sequences and XMODEM/YMODEM file sending** (#199,
  [guide](docs/user-guide/console.md)): next to a mapping's console, a
  *Commands* panel keeps saved commands and sequences in three lists — shared (admins edit),
  this mapping's (operators edit) and the account's own — in `config.json`
  (`console_library`, written at once, not a live setting). A command sends text, hex bytes
  or a key (Ctrl-C, BREAK, …), once or every N seconds for a time or a count chosen at its
  start (1 h by default, 24 h at most); a sequence sends, waits for a text or
  a regular expression, verifies, pauses, stops on error texts, paces characters and lines,
  checks the device's echo and asks for parameters (`{ipaddr}`, checked and previewed). Both
  run **on the server**, also on many mappings at once with their own values (a table or
  CSV) and a result each. While a sequence or a transfer runs it alone writes to the device:
  what other clients, consoles and the poll string send is discarded and counted, MQTT writes
  get an error result, RFC 2217 line-setting changes and BREAKs are not applied, and the
  start dialog lists them first; everyone keeps receiving. Jobs show each step's result and a
  downloadable transcript, are audited, are a session of kind `job` in the line's traffic
  history in the name of who started them (also a bootloader environment job: its start and
  end, the DTR / RTS lines it sets, what other writers lost while it held the port), and are
  kept on disk across restarts (`jobs/`: the last 500 or 200 MB; one cut short by a stop of
  ser2netweb shows as interrupted); copying a mapping copies its commands. Files of up to
  64 MB go out with XMODEM (checksum / CRC-16), XMODEM-1K or YMODEM (batch), with retries
  and cancel. The REST API
  1.10.0 offers it all under `/api/v1/console` (feature `console-sequences`; `?wait=` up to
  60 s). Viewers have no commands, as they can't type to a device. Regular expressions are
  compiled and run in a separate worker process with a time limit (a too slow or invalid one
  is refused when saved, or fails its step), never in ser2netweb's own process.
- **Notifications on traffic content** (#194, [guide](docs/user-guide/content-alerts.md)): a
  mapping can have up to 20 content rules (the mapping form's *Content alerts*,
  `options.content_rules` in the REST API) — a text, a regular expression or hex bytes in
  what the device sends, what is sent to it, or both, each with a name, the least time
  between its notifications (60 s by default) and an on/off switch. A match is written to
  the mapping's log and sent as the new notification *Traffic content matched*
  (`content_match`, ticked in Settings → *Notifications*) with the rule, the direction, the
  time and a short excerpt; the generic JSON webhook gets them as fields (`mapping_id`,
  `rule`, `direction`, `matched_at`, `excerpt`, `more_matches`, …); Slack, Discord and
  Teams get the excerpt as plain text (no pings, no masked links, no formatting). The
  matches a rule's interval holds back are counted in its next notification; the content
  notifications have a queue and a limit of their own (10 a minute, shared fairly: the rules
  that notified lately share 6, each its part; one held back waits, its match logged at once,
  and goes out as soon as there is room, the longest unnotified rule first, so a rare alert
  goes out within a minute), so they never hold up or use up the device and link events'.
  The rules run off the event loop on
  what the mapping's runner hands to its monitors, find a pattern split over several reads,
  match text line by line in the mapping's console text encoding — a line once it is
  complete (also after a pause without traffic: a second for what the device sends, a
  prompt; five seconds for what is sent to it), never while it is still arriving — and hex
  in the raw bytes; text and hex rules search each
  batch in C code. **Regular expressions run in a separate process**, fed by a thread of
  their own with the mappings taking turns, where each search (at most 1024 characters) may
  take 100 ms of processor time; a rule over it in three batches within 10 minutes is
  switched off —
  written disabled with the reason (`disabled_reason`, live and in `config.json`), logged
  and sent as the new notification *Content rule switched off* (`content_rule_off`, also
  where *Traffic content matched* is ticked) — and a search that can't be stopped ends the
  process, which starts afresh, so the other rules, the data and the web UI go on. A save
  runs each new or changed regular expression over test texts first and refuses one whose
  search takes ten times the limit there (and warns about one over it or near it); the
  shapes known to take long (`(a+)+`,
  `.*a.*b`, a back reference) are warned about. With *Leave out personal data* on,
  `content_match` carries no excerpt (the rule, the direction, the time and the mapping
  only). The rules are mapping settings, live until saved as default. REST API
  feature `content-alerts`; `config.json` changes only for a mapping that has rules (a
  release before 3.6.0 drops them).
- **Bootloader resets by webhook in one or two steps, through a queue per PDU** (#221,
  [guide](docs/user-guide/bootloader.md)): a profile's webhook reset is one request
  (a PDU's power-cycle call) or two — power off, a wait (`off_s`, default 5 s), power on —
  each with its own URL (a secret), method and body, the parameters an admin's only. Every
  request waits in a queue per target (scheme, host, port): one at a time and a second apart
  by default (an admin's settings on the Bootloader page, `GET/PUT /api/v1/bootenv/settings`),
  with the job's place in it in its progress; one waiting longer than 300 s fails the reset.
  A board is never left powered off: the power-on request is pinned on disk before the power
  off goes out (owner-only), so the outlet switched off is the one switched on (a rotated
  token is picked up by itself; another target only by an admin's explicit choice); it goes
  once the board's own power-off ended, ahead in the queue and never timed out, whatever
  happens (a stop, a failure, a server stop — which sends no new power-off, sends the kept
  power-ons first, ending a running reset's wait, and gives the ones still unanswered a last
  wait at its very end, up to 2 minutes with the admin's gap —; else first at the next
  start); one not answered is retried in the background until it is or an admin cancels
  it, notified as *Board may be powered off* (on by default), and blocks only its own
  mapping's and outlet's jobs. A job on a mapping whose profile resets by webhook holds its
  outlet for its whole run (one board, two consoles). Every request is audited. Command and
  DTR / RTS resets are unchanged.
- **Bootloader environment management for U-Boot and other bootloaders (preview)** (#201,
  [guide](docs/user-guide/bootloader.md)): from a mapping's console (*Bootloader…*)
  and the new *Bootloader* page, a board's environment is read (kept as a snapshot with the
  board's identity), compared with a profile, another snapshot or the mapping's **default
  environment**, and written: profiles with parameters (`{ipaddr}`), applied in merge, exact
  or factory (`env default -a`) mode, single variables, many boards at once with values per
  mapping or per the board's `serial#`, or a **text file applied in one go** from the REST
  API (`?wait=` up to 60 s). Each apply reaches the prompt (a reset by the board's command, a
  DTR / RTS pulse or a webhook, then the autoboot stop, also a keyed one), probes the board,
  keeps a backup, checks size, identity, write-once and protected variables and the RAM
  address first, writes with **loady + crc32 + env import**, **setenv** lines escaped for
  hush or the simple parser (paced, echo-checked) or **fw_setenv** from Linux (base64 through
  the console), reads it all back and only then runs `saveenv`: nothing is stored before, a
  failed or stopped write is rolled back (a reset, or the values put back; else the mapping
  is marked — on disk before the first change, so also when the server stops or crashes
  mid-way — and no job saves its environment until the board is reset), and `saveenv` counts
  as stored only on its return code (`saveenv && echo <nonce>` on hush; on the simple parser
  a known answer, else "storage unknown"), a failure is tried again and reported as "storage
  unknown" with how to recover, and a server stop, a restart or an update waits for its
  answer. A job never starts with a bare Enter (U-Boot would repeat the last command): Ctrl-U
  and a blank line; it never resets a board that does not answer (it may run someone's
  command) unless asked to and nobody used the console for a minute; after a reset that shows
  "bad CRC, using default environment" nothing is saved over the stored environment. Hidden
  variables (".name") are read with `printenv -a`. `ethaddr`, `serial#` and the profile's
  protected variables are written back in every mode; forcing is an admin's flag. Names and
  values that a command line would read (`;`, `$`, a leading `-`, control characters,
  backslashes on a setenv line) never reach a board; the reset webhook takes an admin's
  values only. Operators read, compare, apply saved profiles in merge mode and return a board
  to its default; exact / factory mode, profiles and defaults are an admin's, and a new API
  token scope **Bootloader: apply** (`bootenv-apply`) lets a provisioning script apply in
  every mode and reach nothing else. Profiles' secret fields (the stop string, the Linux
  password, the reset webhook) are never shown. REST API 1.10.0, feature `bootloader-env`
  (listed under `preview` in `GET /api/v1/info`); tested against a U-Boot simulator and, in
  CI, Debian's U-Boot 2019.07–2025.01 in QEMU — real boards and vendor U-Boots not yet, so it
  ships as a preview (marked on its pages) and automatic board resets are off until an admin
  sets a profile's reset. After a `saveenv` that did not report success no job resets the
  board until it is stored or someone acknowledges the loss of its RAM copy.
- **Python 3.15** (#195): supported and tested on Linux and Windows like 3.10 to 3.14 (also
  with the optional packages), in the PyPI package's classifiers and the Homebrew formula
  (`python@3.15`).

### Changed
- `/history` is a page of the web UI now: a public URL (Settings → *Reverse proxy*) whose
  path begins with it is left out at the start, with a note, as one beginning with another
  page is.
- **Docker and systemd give a stop up to 3 minutes** (#221): `docker-compose.yml`'s
  `stop_grace_period` is 180 s (was 30 s; `docker run --stop-timeout 180`), and the systemd
  units — also the packages', the NixOS module's and the snap's — set `TimeoutStopSec=180`
  (systemd's default is 90 s). A stop is still done in seconds; it takes longer only while a
  bootloader job waits for saveenv's answer (up to 30 s) or power-on requests of two-step
  webhook resets are still unanswered (up to 110 s, at its very end; was 2 minutes, so the
  longest stop, 169 s with the traffic history's close, stays 11 s under it). An existing compose
  file or `docker run` keeps its 30 s until it is changed: power-on requests cut off then are
  sent first at the next start.
  The OpenRC scripts of the Alpine and Gentoo recipes wait 180 s before a KILL
  (`retry="TERM/180/KILL/5"`, OpenRC's default is 5 s) and the Homebrew service sets
  `stop_timeout 180`; FreeBSD's `rcshutdown_timeout` (90 s) and MacPorts' fixed 20 s limit a
  stop there, as `docs/PACKAGING.md` says.
- `ser2netweb --about` lists the archive destinations' packages too (asyncssh, bcrypt,
  smbprotocol), and the release checks of the executables and the Docker image fail when one
  of them is missing or does not import.

### Fixed
- **An update folder on a Windows share is taken on every Python** (#223). Settings → Updates'
  `folder` source (since 3.3) was checked with Python's own idea of an absolute path, whose
  answer changed with its version: on a pip install on Windows with Python 3.10 a share's
  root (`\\server\updates`) was refused, and a path without a drive (`\updates` up to Python
  3.12, `/updates` on every one: the current drive's) was taken. The check is ser2netweb's
  own now, with the same answer on every Python: on Windows a drive's path (`D:\updates`) or
  a share's (`\\server\share…`, also `\\?\UNC\…` and `\\?\D:\…`), never `\x`, `/x`, `C:x`
  or an NT path `\??\…` (which Python 3.13 already refused); elsewhere a path beginning
  with `/`. A folder of another system (a Windows path on Linux, a POSIX one on Windows, or
  `\updates`, from a configuration copied over) is not used, with a note in the log and on
  Settings → Updates, and stays in `config.json` as it was. The archive destinations'
  folders use the same rule.
- **Races that made tests fail now and then, fixed in the program** (#196): the CAN helper's
  USB watcher could give back an adapter that a loan's end had just given back (one more
  usbip unbind and a stray "ended" record); on Windows with Python before 3.13 the dashboard
  sent a mapping table again for nothing when a client's connection time rounded the other
  way; on Windows the updater could miss an update handed over by `ser2netweb --update`
  while its state file was being replaced, until the next refresh. The tests that waited a
  fixed time now wait for what they check.
- **A download that fails on the way breaks off instead of looking complete.** An answer
  streamed as it is made (a traffic history download, also the other streamed downloads of
  the web UI and the REST API) whose making failed in the middle ended as a complete `200`:
  the file was cut short without a word. The web UI's gate is a plain ASGI middleware now,
  so such a failure aborts the connection (the client sees an incomplete download) and
  all.log says `broken off`; the history's exporters raise on a block or segment they can't
  read instead of leaving it out. Every other answer is as before.
- **A CAN bus's live pcapng stream no longer ends after about 2 seconds on Python 3.10.**
  The live capture of a bus (`/api/v1/can/buses/<id>/pcap` and its web UI twin, since 3.2)
  waited for frames with a timeout whose error it did not catch on Python 3.10 (where
  asyncio's TimeoutError is a class of its own): the stream stopped at the first quiet
  2 seconds and looked complete. It now runs until the reader stops it.
- **Standalone builds: loading a CAN database no longer unpacks the whole program again.**
  The parser process of a standalone (onefile) build unpacked its own copy of the bundle
  (about 60 MB) for every database it read, and left that copy in the temporary folder when
  a parse was stopped (too slow, too much memory). It now runs from the server's own unpacked
  copy; helper processes are asked to end (their input closed) and killed only when stuck,
  ignore a Ctrl+C or service stop meant for the server, and on Windows end with it. The
  timeout and the memory watch now reach the parser itself (before, its launcher), so **in
  the Windows standalone build the parser's 1024 MB memory limit applies for the first
  time**: a very large ARXML file that loaded there before may now be stopped with "needed
  more than 1024 MB of memory".
- The CAN bus form's script refuses a field key that would reach an object's prototype
  (`__proto__`, `constructor`, `prototype`); the keys come from the form itself, so nothing
  could set one, but the guard keeps it that way (code scanning alert 37).
- `ser2netweb-can attach --vcan` refuses an empty or blank interface name, which would have
  bound the CAN socket to every CAN interface of the host, with a message instead of a
  traceback (code scanning alert 36).

## [3.5.0] — 2026-12-11
**Update rings and fleet updates.** Nodes of a LAN cluster can be put in an early or a main
ring: the main ring installs a release by itself only once the early ring has run it
healthy (and a set number of days has passed), and holds a release an early node rolled
back (#182). A new page in every ser2netweb, *Fleet updates*, shows and updates this node,
the cluster's peers and remote nodes added by their address and a least-privilege API token,
with a pinned TLS certificate and an admin-started scan of a subnet to find them (#183).

**Upgrading from 3.4.x:** nothing has to change: every node starts in the main ring with no
wait, as before, and *Fleet updates* is empty until an admin adds a node. Going back to 3.4
or older drops the update ring's settings, the remote nodes and the tokens with a scope at
its first save of `config.json`, so those tokens stop working there.

### Added
- **Update rings** (#182, [guide](docs/user-guide/fleet-updates.md#update-rings)): in a LAN cluster, nodes in
  the *early* ring take a release as before; a node in the *main* ring (the default)
  installs it by itself (the mode *Automatic*) only once every early-ring node heard from
  in the last day runs it, or a newer one, well (its check of itself passed, or it was
  updated another way, and it has been up half an hour), an early-ring node was seen
  running it at all (a silent early ring opens nothing), and at least *Main ring waits at
  least* days (`updates.ring_wait_days`, 0–60) have passed since the first one did (without
  an early-ring node: since this node found it). An early-ring node that fails a release or
  is rolled back from it holds that release for the main ring — also seen when it went on
  to a newer one since (each node tells the releases that failed there) — remembered across
  its silence, a ring change and a restart until a later installation of it there holds;
  so does one that went silent while installing it or checking itself after it. One silent
  for longer than a day is not waited for, one silent for a week is forgotten; an early-ring
  node ID that several nodes use (copies of one installation) keeps the gate waiting. An
  admin's approval does not open the gate; *Install* and a rollout from the cluster panel
  don't wait. Settings → *Updates* → *Update ring*
  (`updates.ring`: `early` / `main`); the dashboard's banner and Settings say when this
  node installs the release, what it waits for (each early node: yes / not yet) or what
  holds it; the cluster panel has a *Ring* column with the early nodes first; the log and
  the audit log say when a release's gate opens or holds it (`update_ring_open`,
  `update_ring_hold`). The nodes tell their ring and the releases that failed there in
  `/api/cluster/local` (the cap `update-rings`, `updates.ring`, `updates.failed`); a
  main-ring node reads those answers only while a release is offered — in the mode
  *Automatic* at most every 15 minutes (hourly while the ring changes nothing) and just
  before it installs, in the other modes only when a page or the REST API shows the ring —
  and keeps what the early nodes said in `update-state.json`; an early-ring node never asks.
  REST API 1.8.0 with the feature `update-rings`: `install.auto.ring` in
  `GET /api/v1/updates`, the auto state `waiting-ring`. With no early-ring node and no wait —
  the default, and every node upgraded — the gate is open at once, as before; such a node
  in the mode *Automatic* with the LAN cluster on reads the other nodes' answers once an
  hour while a release is offered. The two settings are written to `config.json` only when
  they are not the default; a release before 3.5.0 ignores them (and leaves them out when it
  saves).
- **Fleet updates** (#183, [guide](docs/user-guide/fleet-updates.md#fleet-updates)): a page in every ser2netweb
  (the top bar's *Fleet updates*, admins only) with this node, the LAN cluster's nodes and
  **remote nodes** added by their address and a REST API token this node keeps: each one's
  version, installation (and whether it updates itself), what its update check found, its
  ring, when it last answered and its state. Tick nodes, then **Refresh**, **Check now**,
  **Approve**, **Install** (each node's release, or one chosen where they offer it; this node
  last) or **Roll out** (the cluster panel's rollout, remote nodes too: one first, then a few
  at a time, stopping at the first failure); each node's result stays shown and in the
  audit log (`fleet_check`, `fleet_approve`, `fleet_install`). A node that does not update
  itself shows its command. Cluster nodes are asked with the signed cluster calls (a 3.5.0
  node with `allow_peer_install` on also takes *Check now* and *Approve*: the cap `fleet`);
  remote nodes through their REST API. **Adding a node:** its certificate's SHA-256
  fingerprint is shown to confirm (Settings → *Admin TLS* shows a node's own now) and pinned,
  self-signed certificates included; another certificate is refused before anything is sent
  until an admin confirms it (one a trusted CA issued for the name is taken). Plain HTTP only
  with *I trust this network* for that node. *May install updates* (on by default; off:
  monitor only). The token is pasted, or made on the node with the user name and password
  of a local admin there, which are sent once and never kept (`POST /api/v1/fleet/enroll`:
  the sign-in's limits, two-factor code, audited as `api_token_enroll`). **Tokens with a
  scope** (Settings → *REST API token* → *More tokens*): *Fleet: monitor* (GET `/info`,
  `/status`, `/health`, `/updates`) and *Fleet: monitor and update* (also check now, install,
  approve); every other route refuses them. **Scan the network…**: an admin-started scan of
  at most a /24 of a private network, on up to four ports, asking only `GET /api/v1/health`
  (audited as `fleet_scan`). REST API 1.9.0 with the feature `fleet`: `GET`/`POST
  /api/v1/fleet/nodes`, `DELETE /api/v1/fleet/nodes/{id}`,
  `POST /api/v1/fleet/nodes/{id}/certificate`, `GET`/`POST /api/v1/fleet/actions` (an admin
  token; no token in any answer); `GET /api/v1/updates` has `ring` and `ring_wait_days` in
  every mode, `GET /api/v1/info` the node's `name`, `id` and the caller's role and scope. In
  `config.json`: `fleet` (the remote nodes and their tokens) and `scoped_api_tokens`, both
  written only when there are some, kept by a backup restore unless its credentials are
  restored too; a release before 3.5.0 notes them as unknown keys and leaves them out when it
  saves, so the tokens with a scope stop working there. The cluster panel's warning that the
  nodes run different versions is a note when only the early ring is ahead. `/fleet` is a
  page now: a public URL (Settings → *Reverse proxy*) whose path begins with it is left out at
  the start, with a note, as one beginning with another page is.

## [3.4.1] — 2026-12-11
A fix for the serial port watcher as ser2netweb stops, and the web UI's texts for the live
changes of 3.4.0. **Upgrading from 3.4.0:** nothing has to change. The REST API's answer to a
start or stop of a mapping or a CAN bus no longer has `warning`, which since 3.4.0 could not
happen any more.

### Changed
- Starting and stopping a mapping or a CAN bus have no path for a `config.json` that can't
  be written any more: since 3.4.0 they are live and write nothing to it. The message
  "Stopped, but config.json could not be saved … it starts again when ser2netweb restarts"
  is gone, and the REST API's answer to a start or stop (`POST /api/v1/mappings/{id}/stop`,
  `POST /api/v1/can/buses/{id}/stop`, …) never has its `warning` (the API description keeps
  the field, as not sent). A start or stop the configuration refuses changes nothing.
- A CAN bus's *Bit timing* tab says what its two buttons do differently: *Apply while the
  bus runs* (was *Apply to this bus now*; admins, and operators where the bus allows it)
  sets the bit timing on the running adapter at once, without starting the bus afresh, so
  its clients stay connected; *Apply and start the bus afresh* (was *Save in the bus's
  settings*; admins) puts it into the bus's settings as the form's *Apply* does, and the bus
  starts afresh with it. Each has a hint under it; both are a live change of the bus.

### Fixed
- The serial port watcher no longer hands out the port list of a scan that was still being
  taken when it stopped: the scan ran on and gave its list back to the engine's lookup of a
  port by its USB identity, as if the watcher still ran. Only while ser2netweb stops; it
  made `tests/test_port_watcher.py` fail now and then on Windows.
- Web UI: texts that still said a change of a mapping or a CAN bus is saved, where since 3.4.0
  it is applied (live) now say so: the CAN bus form's *Enabled* ("the bus starts when it is
  applied"), the continuous trace, a periodic frame's *Apply changes*, the mapping form's
  TLS upload and retained MQTT commands, and the notices of a mapping changed or deleted
  while its form was open. A CAN bus's *Settings* tab no longer says that what it sets is
  not saved and lasts until the bus restarts: since 3.4.0 it is a live change of the bus.

## [3.4.0] — 2026-12-11
**Live and default settings.** A change of a mapping or a CAN bus, from the web UI, the REST
API or a cluster node, now applies at once and is *live*; `config.json` keeps its *default*,
which the next start runs, until the change is saved as default or put back to its default
(#175). Also new: a way back for pip / pipx updates, an admin's switch for the accounts'
access tokens, the user guide in the distribution packages, and fixes for the Linux
updater, the CAN helper and CAN adapter loans.

**Upgrading from 3.3.x:** **a script that changes mappings or CAN buses through the REST API
must call `POST /api/v1/mappings/{id}/save-default`** (`POST /api/v1/can/buses/{id}/save-default`,
or `POST /api/v1/live-changes/save-default` for several) **to keep a change across a restart
of ser2netweb**; without it, the next start runs the default in `config.json` again. The
requests and answers are otherwise those of 3.3 (new fields only). The same holds for a 3.3
cluster node that edits, starts or stops a 3.4 node's mapping: the change is live there. On
the Linux binary under systemd, run this release's `ser2netweb-install.sh` once for the
updater's new units. Nothing else has to change: `config.json` keeps its format, and the
accounts' access tokens stay on.

### Added
- **Live and default settings for mappings and CAN buses** (#175): a change of a mapping or
  a CAN bus applies at once and is *live*; `config.json` keeps its *default*, which is what
  the next start runs, until the change is saved as default. A mapping or bus can be saved
  as default or put back to its default on its own, or all live changes at once; one that
  would clash with the default or the live version of another (two mappings on one port) is
  refused with the other one's name, and what is saved as default or put back to default is
  held to the rules an edit is (ser2netweb's own ports, port pools, serial ports, the admin
  UI's TLS key, MQTT client IDs and topics). A live delete keeps the mapping's logs and
  traces and a CAN bus's folder (its databases, replays) until the delete is saved as
  default, so going back to the default finds them; a mapping or bus that exists only live
  goes with its files when it is deleted or put back to default. A CAN bus's database file
  detached live stays while its default attaches it, and goes once neither does. A timed
  capture's end is kept in the default too (it still survives a restart). Live changes that are not saved are named in the log and in the audit log
  (`live_changes_dropped`) when ser2netweb stops, and listed by the update dialog and the
  approval of the mode *Automatic* ("N live changes are not saved as default and will be
  lost"); an admin's install then needs *Install anyway*, while the mode *Automatic* and a
  fleet rollout install all the same and say in the log how many they drop. Audit records `mapping_save_default`,
  `mapping_revert`, `can_bus_save_default`, `can_bus_revert`, `live_save_all`,
  `live_revert_all` (REST API: `api_…`). `config.json`'s format does not change.
- Web UI: a **Live change** / **Added live** badge on the mappings' and CAN buses' rows, a
  greyed **Deleted live** row for what was deleted live, **Save as default** and **Back to
  default** per row (each asks first) and in a banner above the lists that counts the live
  changes ("N live changes … are lost when ser2netweb restarts"); the mapping form's and the
  CAN bus form's **Apply** and **Apply and save as default**, and their **Differences from
  the default** (setting, default, live value; a password only as changed) with **Back to
  default**, also on a CAN bus's page. Turkish: canlı / varsayılan.
- REST API 1.7.0 (feature `live-settings`): `live_change` (`null`, `changed`, `added`) on
  every mapping and CAN bus in an answer and `saved` on an edit's; `GET /api/v1/live-changes`;
  `GET /api/v1/mappings/{id}/default`, `POST /api/v1/mappings/{id}/save-default`,
  `POST /api/v1/mappings/{id}/revert` (operator tokens; also for a mapping deleted live);
  `GET /api/v1/can/buses/{id}/default`, `POST …/save-default`, `POST …/revert` (admin
  tokens; also under the web UI's `/api/can`); `POST /api/v1/live-changes/save-default` and
  `POST /api/v1/live-changes/revert` (body `{"mappings": [...], "can_buses": [...]}`, none:
  all; CAN buses need an admin token). `404` for an unknown id, `409` (`conflict`) naming
  the other mapping or bus a clash is with, `412` for a stale `If-Match`, which
  `PATCH /api/v1/mappings/{id}` now takes too. `openapi.json` describes them.
- LAN cluster: a node's `/api/cluster/local` has each mapping's and CAN bus's `live_change`,
  its `live_changes` and the cap `live-settings`; the fleet view shows a peer's live changes
  (badges, its mappings deleted live) with **Save as default** and **Back to default**
  through the new signed calls `mapping-save-default` and `mapping-revert`, and its edit
  form's **Apply and save as default**. A peer without the cap (3.3 and older) is shown and
  managed as before.
- Updates, pip / pipx: a way back, as the Windows exe and the Linux binary have. Before pip
  replaces it, the version that runs is kept as a wheel in `updates/previous/` of the data
  folder, made of its own files as pip installed them (each checked against the SHA-256 pip
  noted; nothing is downloaded for it). A new version that does not run as the one before
  did (its check of itself after the restart), or that is started a third time after two
  starts that did not finish that check, installs that copy again
  (`pip install --force-reinstall --no-deps --no-index`) and says so (*rolled back*,
  `update_failed`); the version before runs from the next restart. The copy stays until the
  next update, for going back by hand ([guide](docs/user-guide/updates.md)).
- **A switch for the accounts' access tokens** (Settings → *Access tokens*, for admins;
  `personal_tokens_enabled` in `config.json`, [guide](docs/user-guide/rest-api.md)): off, no
  account can make a personal access token, and the ones there are refused with 401
  (`personal access tokens are switched off`), an open CAN stream's too, until it is on
  again; they are kept, not deleted. A CAN adapter lent over USB/IP with such a token goes
  back then, as when that token is revoked or expires (the lease never runs past it), and
  one lent in the web UI goes back once its account is deleted or drops below operator
  ([CAN.md](docs/CAN.md#when-a-lease-ends)). On by default, as before: a `config.json`
  without the key reads as on, and the key is written only while the switch is off. A
  change is in the audit log (`access_tokens_switch`); a backup restore takes the switch from
  the backup only with its accounts and credentials. **Going back to 3.3 or older** (also an
  update rolled back by itself): the accounts' tokens work there again, and its first save
  of `config.json` drops the key, so after upgrading again the switch is on until an admin
  switches it off once more.
- The `.deb` / `.rpm` packages install the user guide, `GUIDE.md` and its Turkish twin
  `REHBER.md`, in `/usr/share/doc/ser2netweb`, and so do the distributions' recipes in
  `packaging/` (Debian, Fedora, openSUSE, Arch, Alpine, Gentoo) with the READMEs.

### Changed
- The changes of mappings and CAN buses no longer write `config.json` (see Added): the
  mapping form, a cluster node's remote edit, the REST API's POST / PUT / PATCH / DELETE,
  start, stop and restart, Copy, the CAN bus form, its periodic frames and databases. Their
  requests and answers are as before; the messages say "applied" instead of "saved". The
  other settings (accounts, tokens, the Settings sections, port pools, …) are saved at once
  as before, with the default mappings and buses.
- An import (Settings, `POST /api/v1/import`, a backup's "only its mappings") makes its
  mappings and CAN buses live; the port pools it brings are saved. A reload of
  `config.json` (SIGHUP, `--reload`, Settings) and a backup restore set the defaults: a
  mapping or bus without a live change runs the new default, one with a live change keeps
  it; a reload whose defaults would clash with a live change is refused, naming it. Port
  pools are checked against the default mappings too, and Copy keeps clear of them.
- A mapping or CAN bus without an id in `config.json` (written by hand) gets one at start,
  and the start writes it into `config.json` (before, it got a new one at every load).
- The adapter settings set on a running CAN bus (its settings panel, `PUT …/settings`, the
  WebSocket's `settings`) are a live change of the bus, without a restart of its hub: saved
  as default they are kept (before, they lasted until the bus started afresh); put back to
  default, the bus starts afresh with the saved ones.
- The mapping form's *Save changes* is now *Apply* (live), next to *Apply and save as
  default*; the CAN bus form's *Save* likewise. A delete asks with what it keeps until the
  delete is saved as default. The audit records of live edits have `(live)` after their
  detail (`mapping_save`, `api_mapping_patch`, `can_bus_update`, `cluster_remote_save`, …).

### Fixed
- Updates, mode *Automatic*: a release that waits for an admin's approval is said to be
  installed from this node's own start in the maintenance window (the window's start plus
  the node's spread), as the text after the approval says, not from the window's start.
  `GET /api/v1/updates` has that time as `install.auto.window.node_at`.
- Updates, the Linux binary under systemd: when root's updater is killed, or the machine
  goes down, after it put the new binary in place, its next run finishes the update: the new
  version's check of itself (asked for again where its report is missing), then the new
  binary kept or the one before put back. Until now the new binary stayed without that
  check. The updater keeps a note for it next to the binary (`.ser2netweb.update`), and
  `ser2netweb-update.path` starts it for that note at once and at boot; should the new
  binary not run there at all, `ser2netweb-update.service` has the binary before finish
  it. Run `ser2netweb-install.sh` of this release once for these units (with older ones
  the update is finished at the next update). It covers the updates this release's
  updater installs (the installed binary is the updater): from 3.4.0 to a later release.
- The CAN helper (`ser2netweb helper`, `ser2netweb-helper.service`) stops cleanly when
  another SIGTERM or SIGINT comes while it writes its line about the first one (a busy
  journal): it ended with `RuntimeError: reentrant call` and exit status 120 instead. Its
  signal handler now only asks it to stop; the line is written as it ends.

## [3.3.1] — 2026-12-06
A fix for decoding a CAN bus's signals. **Upgrading from 3.3.0:** nothing has to change. This
is the first release 3.3.0's update check can offer: admins see it, and nodes set to
*Automatic* install it in their maintenance window (a patch release they verified through
GitHub).

### Fixed
- A CAN bus's signal databases are read again when they change just as the previous
  reading ends (a database uploaded, attached or detached): such a change was dropped and
  the bus kept decoding with the databases it had until the next change (#169).

## [3.3.0] — 2026-12-05
**Updates.** ser2netweb tells admins about a new release, installs it with one click and
goes back by itself when the new version does not come up (the Windows exe and service, the
Linux binary under systemd, pip / pipx), installs patch releases by itself in a maintenance
window, and updates a LAN cluster's nodes one after another from one of them. Releases come
from GitHub, a network folder or web server, or another cluster node, and are trusted through
GitHub (SHA-256 and GitHub's attestations), without a signing key of ser2netweb's own
(#161–#164).

**Upgrading from 3.2.x:** ser2netweb now looks for a new release once a day by itself (the
update check, on by default: mode *Notify*, from GitHub) and shows it to admins; nothing is
downloaded or installed unless an admin installs it. The check asks GitHub's API for the
latest release with `User-Agent: ser2netweb` and nothing about the installation (no
version, no id, no host name); GitHub sees the server's address.
[`docs/PRIVACY.md`](docs/PRIVACY.md#what-leaves-the-host)
says exactly what is sent. To keep it off: Settings → *Updates* → *Mode*: *Off*, or
`"updates": {"mode": "off"}` in `config.json` (then `ser2netweb --reload`): off, nothing at
all is sent. A `config.json` without `updates` reads as the default, and the section is
written only once it differs from it. The first check comes 15 to 45 minutes after the
start.

### Added
- **Updates** (Settings → *Updates*, `updates` in `config.json`, [guide](docs/user-guide/updates.md)):
  a check for a new release every 24 hours (`check_every_h`, 1–168, with jitter, GitHub's
  ETag and rate limit respected), from GitHub, a folder that holds a release (a network share
  for machines without internet access), a web server with the same files, or another
  cluster node (below); the first that answers wins. A release is trusted through GitHub, without a
  key of ser2netweb's own: its `update-manifest.json` must agree with `SHA256SUMS` and the
  SHA-256 GitHub's API lists, and GitHub must attest that `release.yml` built it for that
  tag; a folder's or web server's release is compared with GitHub's when GitHub can be
  reached (`require_github_match`). A newer release is shown to admins on the dashboard
  with its notes and the command for this kind of installation (the Windows exe or service,
  the Linux binary, `.deb` / `.rpm` with or without the repository, AUR, pip / pipx,
  Homebrew, snap, winget, Scoop, Chocolatey, a distribution's package, Docker, a source
  checkout); a pre-release or an older version is never offered; one whose files don't
  match is refused and logged as a warning. Modes *Off*, *Notify* (the default),
  *Download* and *Automatic* (below).
- **Installing an update with one click** ([guide](docs/user-guide/updates.md)): where the
  installation can replace its own program (the Windows exe and service, the Linux binary,
  a pip / pipx environment), admins get *Install X.Y.Z…* in the dashboard's banner and in
  Settings → *Updates*. A step before it lists what the installation would interrupt (a
  lent CAN adapter, a capture, a replay, a job, a timeline recording, a mapping's timed
  capture, an import that waits) and how many clients it disconnects. This installation's
  file is downloaded into `updates/staged/` in the data folder and kept only with the size
  and SHA-256 of the manifest; from GitHub the attestations of the manifest and of that
  file are both required (one that can't be asked means "try again later"); a folder's or
  web server's release that could not be compared with GitHub is installed only with an
  admin's approval for that version, kept in the audit log. `config.json` is kept in
  `backups/` before the installer takes over; the new version checks at its first start
  that the mappings and CAN buses that ran before run again, and a service's installer puts
  the version before back when they don't. The page shows the progress and how it ended;
  the audit log has `update_install`, `update_approve`, `update_installed` and
  `update_failed`. Never installed: the same or an older version, a pre-release, a refused
  release; a version whose installation failed is not downloaded again by itself. The mode
  *Download* fetches and verifies a release as soon as it is found; other kinds of
  installation keep the command for their own tool.
- **The Windows service updates itself** ([guide](docs/user-guide/updates.md)):
  the staged exe runs as a separate installer that stops the service, puts itself in place
  of the service's exe in `%ProgramFiles%\ser2netweb`, starts the service and waits up to
  two minutes for the new version's check of itself; a version that does not start or
  reports a problem is replaced by the one before, which is kept as
  `ser2netweb.exe.previous`. Its log is `updates\update.log` in the data folder. An exe run
  by hand replaces its own file and runs the new version from its next start.
- **The Linux binary updates itself** ([guide](docs/user-guide/updates.md#linux-binary-the-updater)):
  `ser2netweb-install.sh` adds `ser2netweb-update.path` and `ser2netweb-update.service`, a
  root updater the service account can only ask: it takes nothing from the data folder on
  trust, verifies the release itself from GitHub (or from a folder or web server named in
  root's `/etc/ser2netweb/update-trust.json`, written with `--update-source`), keeps
  `/usr/local/bin/ser2netweb.previous`, restarts the service and its helper and goes back
  when the new version does not check out. `--no-self-update` leaves the updater out.
- **Automatic installs** ([guide](docs/user-guide/fleet-updates.md#automatic-installs)): the mode *Automatic*
  installs by itself a patch release this node verified itself (GitHub's attestations, or a
  folder's, web server's or cluster node's release this node compared with GitHub's itself;
  never one that rests on a relay's vouch alone), on the Windows service and on the Linux
  binary under systemd, inside the maintenance window (spread over a cluster's nodes by
  their IDs, never in its last five minutes) and while nothing runs that it would
  interrupt; once per version and window, as `auto` in the audit log. A minor or major
  release, and one this node did not verify itself, waits for an admin's approval
  (*Approve for the window* in the dashboard's banner and Settings → *Updates*,
  `POST /api/v1/updates/approve`; `update_approve` / `update_unapprove` in the audit log),
  and the next window installs it. `updates.window.missed` `at-start`: a node that was off
  during its window catches up ten minutes after its start. `updates.allow_peer_install`
  (off by default): another cluster node's admin may have the release this node verified
  itself installed here (a rollout from the cluster panel). `GET /api/v1/updates` has
  `install.auto`; the REST API's feature `update-auto`.
- A ser2netweb that runs follows an update `ser2netweb --update` started on its data folder
  within seconds: it shows it as being installed, notes which mappings and CAN buses run
  for the new version's check of itself, and reports how it ended (a refusal of root's
  updater at once).
- `GET /api/v1/updates` (any token: the status, without folder paths, URLs or other paths)
  and `POST /api/v1/updates` (an admin token: check now, at most once a minute);
  `install` in that status and `POST /api/v1/updates/install` (an admin token: 202, or 409
  `busy`, `not_found`, `not_installable`, `approval_needed`, `updates_off`). The REST API is
  1.6.0 with the features `updates` and `update-install` (and those of the automatic installs
  above).
- The notification events *New ser2netweb release* (`update_available`, once per release),
  *ser2netweb updated* (`update_installed`, the first start of a newer version) and *Update
  failed* (`update_failed`), off until ticked, like the others.
- The LAN cluster's nodes say whether they check for updates and what they found (the cap
  `updates`, `updates` in `/api/cluster/local`); the dashboard's cluster panel lists each
  node's version and update state.
- **Updates through the LAN cluster** ([guide](docs/user-guide/updates.md): *From another cluster
  node*): a node in the mode *Download* that reaches GitHub, a folder or a web server also
  downloads the files of the release it verified that the other nodes' installations take
  (each node now says in `/api/cluster/local` which file it takes and its installer's kind),
  checks each against the manifest (from GitHub with its attestation) and keeps them in
  `updates/relay/` (the newest release only, at most 1 GiB), for the other nodes alone:
  `GET /api/cluster/update` and `/api/cluster/update/file/<version>/<name>`, behind the
  cluster key like the other peer routes (no session, no API token). The source
  `peer <node>` (its ID or name) takes the release from there: compared with GitHub's
  manifest when GitHub can be reached; when it can't, the relaying node's check against
  GitHub vouches for it, and without one it is *not verified* (an admin's approval). The
  Linux binary's installer, which root runs, trusts no node: it installs such a release only
  when a source it trusts has the same, and Settings → *Updates* says so.
- **Updating the cluster** ([guide](docs/user-guide/updates.md#updating-the-cluster)): from one node an
  admin has a release installed on other cluster nodes, one after another (the cluster
  panel's *Update nodes…*, `POST /api/v1/updates/rollout`): the node chosen first alone,
  then the others one to five at a time, this node last; a node that fails, is rolled back
  or says nothing for 20 minutes stops it (no other node is asked, *Update failed*), one
  that is offline, refuses or stays busy for half an hour is skipped, *Stop* asks no other
  node. Each node installs only what its own check offers and verified itself, on an
  installation that restarts by itself, and only when its admin set
  `updates.allow_peer_install` (off by default); the request is signed with the cluster key
  (never the raw key of a node running 2.8.0 or older) and names the version, the rollout
  and who asked, nothing else (`POST /api/cluster/update/install`). The progress survives
  the coordinating node's own restart (`updates/rollout.json`); the audit log has
  `update_rollout_start`, `update_rollout_stop` and `update_rollout_end`.
  `GET /api/v1/updates/rollout` and `POST /api/v1/updates/rollout/stop` (an admin token),
  the REST API feature `update-rollout`; the cluster's cap `rollout`, and in each node's
  `updates` whether its installer restarts it, its install state, its last installation and
  whether it takes another node's install request.
- `ser2netweb --check-update` checks once and says how to update this installation (exit 0
  up to date, 2 a newer release, 1 a failed or refused check); `ser2netweb
  --make-update-mirror DIR [--version X]` fills a folder with a release from GitHub, every
  file checked against `SHA256SUMS` and GitHub's attestations, for the folder source;
  `ser2netweb --update [--version X] [--from DIR] [--yes]` installs a newer release with
  the rules of the web UI's *Install* (it asks first; exit 0 installed or up to date, 1 not
  installed).
- Every release also has `update-manifest.json` and the PyPI package's wheel and sdist,
  listed in `SHA256SUMS` and attested like the executables
  (`python -m ser2netweb.updates.manifest build` / `verify` in `release.yml`).

### Changed
- **Documentation:** the READMEs are a short front page now (what ser2netweb is, every
  feature in a line, installing, a quick start, examples); the details they had moved to the
  guide [`docs/GUIDE.md`](docs/user-guide/index.md) and its Turkish twin
  [`docs/tr/REHBER.md`](docs/tr/kilavuz/index.md), with the features grouped by topic and
  *Upgrading from 2.9.x* and *Ports below 1024* as sections of their own. Messages and
  comments that named a README section ("README: Ports below 1024", …) name the guide's. The
  guide also corrects what a source install does on an out-of-date `lib/`: it starts and
  warns (it doesn't stop). The `ser2netweb-can` client installs from PyPI.

## [3.2.0] — 2026-12-04
**CAN buses.** A USB-CAN adapter on the computer that runs ser2netweb (a Kvaser Leaf v3, any
SocketCAN adapter, or one that python-can knows) is shared with developers' PCs over the
network: pages with a live trace and sending, a REST API and a live stream, the client
`ser2netweb-can`, socketcand, SLCAN, cannelloni and pcapng services for existing tools,
recordings and replay, DBC signals, diagnosis and driver test tools, and, one PC at a time,
the adapter itself over USB/IP. Every account can also make its own access tokens now. Guide:
[`docs/CAN.md`](docs/CAN.md) (#141). Checked with Kvaser Leaf v3 adapters under Linux 7.0 and
Windows (CANlib 5.53), also lent over USB/IP to both: first each alone, then two of them on
one terminated bus (Linux and Windows): every classic bit rate from 10 kbit/s to 1 Mbit/s with
several sample points, jump widths and segments, CAN FD from 250k/1M to 1M/8M with every
length, non-ISO CAN FD, DLC 9 to 15 and the modes each adapter refuses, both directions at
once without a frame lost or out of order, latency (0.4 ms at 1 Mbit/s), an overnight run at
100 frames/s each way without a loss (8.7 hours on the final code), bus-off, restarts, the
scan, the rest-bus simulation, recordings, the CanKing bridge and lending under traffic ([*The
Kvaser Leaf v3 in practice*](docs/CAN.md#the-kvaser-leaf-v3-in-practice)).
**Upgrading from 3.1.x:** nothing has to change. No CAN bus exists until an admin adds one,
nothing of it runs until then, and a `config.json` without `can_buses` loads and saves as it
is; the mappings, `/api/v1/mappings` and the cluster work as before, with 3.1.x peers too.
python-can and cantools are optional: they are inside the standalone executables (and so the
`.deb` / `.rpm`, winget, Scoop, Chocolatey and the AUR's `ser2netweb-bin`), the snap and the
image; a pip / pipx install takes the extras `ser2netweb[can]` and `ser2netweb[dbc]` (or
`[all]`). A systemd unit copied into `/etc/systemd/system` by hand refuses CAN sockets until
the new one is copied (`ser2netweb-install.sh` run with this release's files installs it).
Three things to know: a public URL whose path begins with `/can` (a reverse proxy's prefix) is
reset at load, as `/can` is now a page of the web UI: give the proxy another prefix; every
signed-in account can now make REST API tokens for itself, acting with its own role and no
more (an admin sees and revokes them; an account removed from LDAP or the OIDC provider keeps
its tokens until its account is deleted here too); and LDAP / OIDC names `api-token`,
`api-token:…` and names in parentheses are refused at sign-in, as the audit log uses them for
tokens.
**Going back to 3.1.x:** 3.1.x drops `can_buses`, the personal access tokens and the two CAN
notification events at its first save (`backups/` keeps the file), and those tokens stop
working there.

### Added
- **CAN buses**, a second kind of object next to the mappings: `can_buses` in `config.json`
  (written only once a bus is set up), **CAN** in the top bar, `/api/v1/can`. A bus is read
  like a mapping (a wrong value is normalised with a note, nothing in it stops a start), its
  network ports are checked against the other buses, the mappings, the port pools, the admin
  UI and the cluster's discovery port, and it follows every change (an edit, a reload of
  `config.json`, a backup restore, an import) without a restart; each bus logs to
  `logs/can/<id>.log` (#142).
- **Listen only or take part in the bus**, which the form makes an admin choose: listening
  only, the adapter never acknowledges and never sends (safe on any bus); taking part, it
  acknowledges every frame, which on a bench with one target decides whether the target's
  frames are acknowledged at all. A bus stored without a choice listens only, and sending is
  off until switched on (#142).
- **Linux SocketCAN adapters with the standard library only:** classic CAN and CAN FD, error
  frames, the kernel's and the adapter's time stamps, the error state and counters, the bit
  timing and modes read without privilege, and the frames the socket dropped counted. An
  adapter is found by its USB serial number or port when its name (`can0`) changes, and one
  that was unplugged comes back with the bus's settings. A Kvaser Leaf v3 needs Linux 6.9 or
  later (`kvaser_usb`). Works with the Leaf v3 as Linux 7.0's driver presents it: its error
  frames give 0 / 0 as the error counters even while error passive, so counters that
  contradict the state are not shown; bus-offs are counted by the driver's bus-off counter (its
  restart counter counts every start); one shot, which `kvaser_usb` doesn't offer, is disabled
  in the form; ser2netweb's own down and up of the interface (a settings change, a flush) is
  not taken for a lost adapter; the health report shows the adapter's firmware (#142).
- **Adapters through python-can** (optional): a Kvaser on **Windows through Kvaser CANlib**,
  with its error state and counters, bus load, serial number, EAN and firmware, and the frames
  another program sends on the channel shown as that program's; PCAN, Vector, IXXAT, gs_usb or
  SLCAN adapters wherever python-can supports them. Works with a Leaf v3 on CANlib 5.53: its
  serial number in CANlib's form (`27449`) or the USB one Device Manager shows
  (`014244-27449`); an adapter plugged in while ser2netweb runs is found without a restart,
  and a bus keeps its adapter when CANlib numbers the channels anew (a virtual channel is
  picked as `0:N`); the LEDs blink for **Blink its LED** while the channel is on the bus; a bit
  rate or listen-only mode that another program holding the channel (CanKing) keeps from
  taking effect is reported, and the bus sets the channel up with its own settings within
  about 5 s of that program letting go; a channel that would acknowledge frames while
  listen-only was asked for is closed again (#150).
- **A simulated CAN bus** (adapter `sim`) that follows the CAN rules in real time (arbitration,
  acknowledgement, error counters and states, bus-off and restart, bit-rate and CAN FD
  mismatches), for trying everything without an adapter (#142).
- **Settings for CAN driver tests**, so the bench adapter matches the device under test or
  provokes its corner cases: CAN FD non-ISO, classic frames with a DLC of 9 to 15
  (`cc-len8-dlc`; sent with `"dlc"` in the REST API and its flag bits in the stream, refused
  as `raw-dlc-off` on a bus without it, shown in the trace, `/frames` and the downloads),
  loopback, presume-ack, triple sampling, and transmitter delay compensation for the CAN FD
  data phase (auto, manual with `tdcv`, or off; `tdco`, `tdcf`; Linux 5.16), in the bus form,
  the Settings tab, `PUT …/settings` and the root helper. Each is off unless asked for; an
  adapter that lacks one (the modes its driver reports) refuses it with the reason, and the
  forms grey it out. Linux reads them back from the kernel, so the status and the diagnosis
  show what the adapter really runs; the simulated bus models them; the bit-timing calculator
  suggests `tdco` above 1 Mbit/s. A Kvaser through CANlib (python-can, Windows) runs non-ISO
  CAN FD and cc-len8-dlc, triple sampling where the device takes it (read back: a Leaf v3 does
  not, and says so) and compensates the transmitter delay itself (TDC auto); CAN FD left to
  the adapter runs the timing Linux gives the same Kvaser, not CANlib's presets, so a Windows
  and a Linux node sample the arbitration phase alike (with the presets they lost 500k/2M and
  1M/8M frames on the bench); loopback, presume-ack, manual TDC and TDC off are refused there
  with that reason. `ser2netweb-can` takes them too: `set --cc-len8-dlc --fd-non-iso
  --tdc-mode …`, can-utils' `123#1122334455667788_C` in `send` and `dump`, a python-can
  `Message` with a `dlc` of 9 to 15, the library's `settings()`.
- **Each frame stamped once, loss never silent, fair sending:** one engine per bus gives every
  frame a sequence number and its time stamps and keeps the recent ones (100 000 by default),
  the rates, the bus load and a table per identifier with its periods; every place that can
  drop frames counts them. Frames from several clients go through one queue per client,
  served lowest identifier first, with at most a few frames inside the adapter (4), a maximum
  age (2 s) and rate limits; a frame nobody acknowledges is shown to everybody as **stuck**,
  with a flush; periodic frames go out at exact deadlines; the identifiers that may be sent
  can be limited; operators take **transmit and settings locks**. Each frame is refused with
  its reason (`listen-only`, `locked`, `id-not-allowed`, …, with a sentence) or confirmed as
  `sent`, and the audit log has what each sender sent, one record a second (#142, #145).
- **The CAN pages** (#143): the buses with their state, adapter, bit rate, traffic and error
  counters, and a page per bus with a live trace that keeps up with thousands of frames a
  second (pause, identifier filter, four time columns, error frames in words, downloads as
  candump, Vector ASC, CSV, PEAK TRC or pcapng), the identifiers with their periods and
  changed bytes, sending with the result in plain words, the periodic list, flush, restart
  after bus-off, locks, live bit-timing changes, the clients and services, **Blink its LED**,
  and **Connect from your PC** with the lines to copy for this bus.
- **A REST API and a live stream** (#143): `/api/v1/can` lists the adapters, creates, changes
  and deletes buses (admins), starts and stops them, gives their status, identifiers and recent
  frames, sends frames with each one's result, keeps a periodic list, changes the bit timing
  live, flushes, restarts after bus-off and takes locks; a WebSocket at
  `/api/v1/can/buses/{id}/stream` (protocol `ser2netweb.can.v1`) streams filtered frames,
  resumes after a reconnect from a sequence number and reports what a slow client lost; `GET
  …/pcap` streams pcapng for `curl -sN … | wireshark -k -i -`. The CAN buses show in
  `/metrics`, `/api/v1/health`, the systemd status line and the cluster's fleet view.
- **Personal access tokens:** under **Settings → Access tokens** every signed-in account makes
  REST API tokens for itself (a script, the `ser2netweb-can` client). Such a token acts as its
  account, with the account's role as it is now and at most the role given to the token, and
  the audit log and the locks name the account. Deleting the account deletes its tokens; an
  admin sees and revokes everybody's (#145).
- **Network services per bus** (#144), each off until switched on, with its own address
  (127.0.0.1 by default), port, allowed clients, client limit and send switch: a
  socketcand-compatible server (python-can's `socketcand`, SavvyCAN; raw, BCM, control and
  ISO-TP modes, the discovery beacon), SLCAN over TCP with the CAN FD extension (python-can's
  `slcan` with `socket://`, `slcand` through socat), cannelloni over UDP and TCP, and a live
  pcapng stream for Wireshark. What their clients send goes through the bus's transmit policy
  and locks. They have no password: keep them on 127.0.0.1 or name the client addresses.
- **Recordings** (#146): captures by hand or on a trigger (a frame pattern, an error frame, a
  bus state, a signal condition, a serial console's text), with the seconds before it from the
  bus's memory and the seconds after it or a stop trigger; the flight recorder's export of the
  recent frames; an optional continuous trace with rotation and retention; candump, Vector
  ASC, CSV, PEAK TRC, pcapng and (with python-can) BLF, optionally gzip. **Replay** of a
  recording or an uploaded log file into the bus through its transmit policy (speed, loops, a
  window, identifier filter and remapping, step mode, pause). **A serial + CAN timeline**
  (`/can/timeline`, operators) with cross triggers (a console's "HardFault" starts a CAN
  capture with its history), exported as text, CSV or JSON.
- **Decoding** (#147): DBC databases read without an extra package (ARXML, KCD and SYM with
  cantools), always in a separate process with time and memory limits, so that a broken or
  crafted file can't stall or exhaust the server; a bus's frames decoded live into signal
  values with plots, and frames sent by signal values with their counters and checksums filled
  in; ISO-TP with UDS, J1939 and CANopen decoders; a **rest-bus simulation** of chosen nodes of
  a database; **CAN alerts** (bus-off, error passive, a silent bus, a missing identifier, a
  signal's threshold, range or change, the error frame rate) through the notifications, as the
  new opt-in events *CAN bus alert* and *CAN bus alert over*; a bus on **MQTT** (frames,
  signals, state, a command topic for sending) or as a **Sparkplug B** edge node, whose
  passwords the API never returns.
- **Diagnosis and driver test tools** (#148): a Diagnosis tab that says in plain words what is
  most likely wrong and what to try (nobody acknowledging, different bit rates, a stuck
  transmit path, bus-off loops, frame loss, a classic node on a CAN FD bus, settings that did
  not take, …); the computer's CAN health report (the kernel against the Leaf v3's Linux 6.9,
  the modules, a linuxcan blacklist, the adapters and drivers, the helper), also in the
  start-up log; a bit-timing calculator (`/can/bittiming`) for Kvaser adapters and common MCU
  controllers (STM32 bxCAN / FDCAN, NXP FlexCAN, MCP2515, SJA1000, ESP32 TWAI) and a bit-rate
  scan in listen-only mode; test jobs for CAN controller drivers (a canfdtest-compatible host,
  a sequence check, an identifier sweep, a load generator, a bit-timing matrix,
  request-to-response latency, expected frames, responders).
- **`ser2netweb-can` 0.1.0, the developer-PC client** (#149): a separate MIT-licensed package
  in `clients/ser2netweb-can` (Python 3.9+, needs only `websockets`): a command (`buses`,
  `status`, `dump` like candump, `send` like cansend, `pcap`, `set`, `lock`, `attach`), a
  client library, the python-can interface `ser2netweb` (`can.Bus(interface="ser2netweb",
  channel="lab-can", …)`, also for `west flash --runner canopen`), and bridges of a bus to a
  local `vcan` (Linux: can-utils, Wireshark, ISO-TP) or a Kvaser virtual channel (Windows:
  CanKing). It reconnects by itself and reports what it could not fetch; TLS certificates are
  verified or pinned by their SHA-256 fingerprint. On PyPI as `ser2netweb-can`
  (`pipx install "ser2netweb-can[python-can]"`): a release uploads it by trusted publishing
  from the sdist and wheel CI built with the hash-locked tools and checked, only when its own
  version is new and not for a pre-release.
- **Exclusive mode (experimental, Linux server):** an operator lends a bus's USB adapter to one
  PC for a time-boxed lease over USB/IP, so the vendor's tools there (the Kvaser driver,
  CanKing, CANlib) use it as if it were plugged in; the bus shows who has it until when, and
  the adapter comes back when the lease is given back or over, or the PC stays away. Works with
  Linux's `usbip` and with usbip-win2 0.9.8.1 on Windows (attaching needs no administrator
  rights; its own reattach after a short cable pull heals within the lease's reattach time, and
  the detach commands end those tries once the lease is over). USB/IP has no encryption or
  authentication: lend on a trusted LAN or through an SSH tunnel (#152).
- **The root helper `ser2netweb-helper.service`** (Linux, off by default): for the CAN
  interfaces an admin lists in `/etc/ser2netweb/helper.json` it sets the bit timing and modes,
  restarts after bus-off, flushes, blinks the LED and raises the receive buffer, and with the
  drop-in `helper-usbip.conf` it lends allow-listed USB adapters. It runs as root with
  `CAP_NET_ADMIN` only, answers root and the `ser2netweb` account only and logs every request;
  the `.deb` / `.rpm` install it, not enabled. Without it, systemd-networkd can set the bit
  rate (`packaging/can/80-can.network`) (#151).
- The optional extras **`can`** (python-can) and **`dbc`** (cantools), inside the standalone
  executables and the Docker image; python-can (LGPL-3.0) is kept as replaceable source files
  in the executables (`SER2NETWEB_LIB_OVERRIDE`), like ldap3. The snap has the `can-bus`
  interface (`sudo snap connect ser2netweb:can-bus`) (#151).
- **A guide for the CAN buses**, [`docs/CAN.md`](docs/CAN.md): the requirements on Linux and
  Windows, setting up a bus, the bit rate on Linux, the pages, what shared and exclusive mode
  each can and can't do, recipes (python-can, can-utils, Wireshark, SavvyCAN, cannelloni,
  slcand, CanKing, Zephyr, pytest), lending step by step and troubleshooting; both READMEs
  have a CAN section, and the Docker, Windows and packaging guides cover CAN (#153).

### Changed
- **REST API 1.3.0:** `/info` lists the features `can`, `can-lend` and `can-record`;
  `/api/v1/health` has `can_buses` and `/metrics` the `ser2net_can_*` series only while CAN
  buses exist; the OpenAPI document describes the CAN calls (#143).
- The top bar of every page has a **CAN** entry. `/can` is a page of the web UI, so a public
  URL's path can no longer begin with it: a stored one is reset at load, with a note (#142).
- The mappings export includes the CAN buses. An admin's import (Settings, or `POST
  /api/v1/import` with an admin token) takes them, merged or replacing; anyone else's leaves
  them out with a warning, and a file without them leaves the buses as they are. Restoring
  *Only its mappings* of a backup brings its CAN buses back too (#142).
- In the LAN cluster a node names `can` among its capabilities and sends a row per CAN bus
  while it has any; the fleet view shows how many of them run, and older nodes ignore both
  (#143).
- **The systemd units allow CAN sockets** (`AF_CAN` in `RestrictAddressFamilies=`). The `.deb`
  / `.rpm` and the recipes' units get it with the package; a unit copied by hand needs the new
  copy, or a drop-in with `RestrictAddressFamilies=AF_CAN` (#151).
- `ser2netweb --about` lists python-can and cantools; `requirements-optional.txt` (source
  installs) installs them too, and the standalone executables and the image grow by them. The
  distribution recipes and the Homebrew formula don't bring them (SocketCAN adapters need
  neither), and the message for a missing one says so (#151).
- CI creates two virtual CAN interfaces on the Linux legs for the SocketCAN tests, and the
  Debian autopkgtest on debian:unstable tests the installed package.

### Fixed
- `requirements-build.txt` installs on its own on Windows too: it now also pins colorama, which
  `build` needs there, at the runtime lock's version and hashes.

## [3.1.1] — 2026-11-14
A fix for the fleet view's mapping editor, a fully type-checked web layer, and a Chocolatey
package with a descriptive title and an icon. **Upgrading from 3.1.0:** nothing has to change.

### Fixed
- Opening or saving a peer's mapping in the fleet view no longer fails with HTTP 500 when the
  peer's answer holds the mapping, or one of its sections, as something other than a JSON
  object: the edit form answers *Could not load the peer's mapping.*, a save shows the form
  again with that message, and nothing is sent to the peer (#121).

### Changed
- The web layer (`ser2netweb.web`) is fully type-annotated, and CI's mypy checks it with
  `disallow_untyped_defs` for Linux and for Windows (#121).
- The Chocolatey package is titled *ser2netweb (serial-to-network bridge)* and shows the
  application's icon (`packaging/ser2netweb.png`, drawn by `tools/make_icon.py --png` like the
  Windows executable's icon) (#109).

## [3.1.0] — 2026-11-14
Device-server features from classic ser2net (packing, one writer, opening the port only while
a client is connected, port pools, connect-out failover), MQTT 5 with Modbus pulses and safe
values, trace files and TLS files handled from the browser and the REST API, xterm.js 6 in
the web console, and signed RPM packages and recipe builds that know they are distribution
packages. **Upgrading from 3.0.x:** nothing has to change; every new feature is off
until it is turned on. **Going back to 3.0.x:** 3.0.x ignores the new settings and drops them
on its next save (`backups/` keeps the file), so pulsed coils stay on, no safe value is written
and a running timed recording stops; delete `cert-notices.json` from the data folder first, or
3.0.x warns at start that the folder is not its own.

### Added
- **Packing for raw TCP and UDP mappings:** `options.pack_gap_ms`, `pack_delimiter` and
  `pack_max_bytes` forward the device's output as frames (a gap without a byte, a delimiter, or
  a frame size, whichever comes first); a UDP mapping sends one datagram per frame. Off by
  default (#120).
- **One writer, read-only listeners:** with `network.writer_client_ips` only clients from those
  addresses send to the device; the others only receive its output, and what they send is
  dropped, counted and logged once. It works with the allow-list, priority clients and
  read-only mappings; at max connections a listener (with *kick old client*, or as a priority
  client) only takes another listener's place, never a writer's, and over UDP only a writer's
  datagram decides where the device's output goes (#120).
- **Open the serial port only while a client is connected** (`network.open_on_connect`, TCP
  server): the port opens for the first client and closes `port_linger_s` (2 s) after the last
  one, so another program can use it in between; the dashboard says *waiting for a client*. A
  port that could not be opened stays shown as *device missing* with the reason: *device lost*
  is notified once, and *device back* only after an open that works (#120).
- **Port pools** (classic ser2net's rotators): one listening TCP port hands each new client to
  the first free mapping of a named pool (Settings → Port pools, `GET`/`PUT /api/v1/pools`,
  `network.pool`), optionally in turn; a client is refused with a Busy line when every mapping
  is in use. A pool that listens more widely than a member's own port (a member on 127.0.0.1,
  the pool on 0.0.0.0) is warned of when it or the member is saved. Pools belong to one node:
  the configuration export and the cluster don't carry them (#120).
- **Connect-out failover:** `network.remote_targets` are tried in order with back-off; the link
  stays on the target that answers and, with `failover_return_s`, moves back to the first once
  it answers again (#120).
- Importing a classic ser2net configuration now carries UDP fixed remote addresses over as UDP
  targets, `chardelay` as packing and rotators as port pools, each with a note in the preview,
  so the same file gives different mappings than in 3.0.x (#120).
- **MQTT 5, per mapping** (`mqtt.protocol` "5"; 3.1.1 stays the default), with paho-mqtt 2.x
  and 1.6: clean start and session expiry, an optional message expiry for retained data so a
  late subscriber doesn't take a stale value for a current one, and the broker's reason codes
  in the log and the status (`reason_code`, `rejected`). Sparkplug B on MQTT 5 always starts a
  clean session, as Sparkplug 3.0 asks (#118).
- **Modbus pulses:** a writable coil with `pulse_ms` is switched off again that long after MQTT
  switched it on; a mapping that stops during a pulse writes the off before it closes the port,
  and an off that can't be written is retried and logged (#118).
- **Modbus safe values:** a writable point with `safe_value` and `safe_after_s` is written to
  that value once the broker connection (Sparkplug B with a primary host: that host) has been
  away that long, once per outage. An outage counts from its first loss and ends once the
  connection has stayed up for 10 s (or for the longest `safe_after_s` of the mapping's points,
  when that is less), so a broker that keeps taking and dropping the client counts as away all
  along; nothing is written while it is connected. Logged, shown on the dashboard and in the
  status (`safe`), and reported by the new notification event *Safe values written* (off
  unless ticked). Never by a read-only mapping (#118).
- **Trace files in the REST API:** `GET /api/v1/mappings/{id}/traces` lists a mapping's trace
  files, `GET …/traces/{name}` downloads one (recorded in the audit log), `DELETE
  …/traces/{name}` and `DELETE …/traces` delete them; as in the web UI's Trace panel they need
  an operator or admin token (#119).
- **Timed recording:** the Trace panel records a mapping whose trace is off for 15 minutes,
  1 hour or 24 hours and then turns the trace off by itself, without restarting the mapping
  (`POST`/`DELETE /api/v1/mappings/{id}/capture`, 1 to 1440 minutes). The end time is stored,
  so a restart keeps it (#119).
- **TLS certificate about to expire** notification (opt-in `cert_expiring`): the admin UI's and
  every enabled TLS mapping's certificate are read daily; one message when fewer than 30, 7 and
  1 days are left and once it has ended, not repeated after a restart, nor when its mapping
  was disabled or the admin UI's TLS was off for a while; a channel the message did not reach
  (the mail server down, say) gets it at the next daily check, and only that channel. `/metrics` has
  `ser2net_tls_certificate_expiry_seconds`, `GET /api/v1/status` lists the certificates (#119).
- **Upload TLS files in the browser** (admins): the admin UI's certificate and key under
  Settings → Admin TLS, a mapping's pair and CA files in its form. Each upload is loaded before
  it is kept (the key must be the certificate's and open with its password; the admin UI's key
  is refused for a mapping and the other way round), stored privately in the data folder's
  `tls/`, set as a path relative to it (`tls/uploaded-…`) and recorded in the audit log; typed
  paths work as before (#119).
- **Clock-step watch:** a system clock set while ser2netweb runs is logged and audited (at most
  once a minute), marked with a `!!` line in running traces, counted in `/metrics`
  (`ser2net_clock_steps_total`) and sent as the opt-in `clock_step` notification; a resume from
  suspend is not a step (#119).
- **Signed RPM packages in the package repositories:** every `.rpm` on
  <https://haliskilic.github.io/ser2netweb/> carries the package signing key's signature, and
  `ser2netweb.repo` has dnf (`gpgcheck=1`) and zypper (`pkg_gpgcheck=1`) check it as well as
  the signed repository metadata. A `ser2netweb.repo` fetched before keeps working, with the
  metadata checked; fetch it again (zypper: remove the repository and add it again) to have
  each package checked. Each package is signed the same way on every deployment; the first
  deployment with signatures changes every `.rpm` once, so `sudo dnf clean metadata` or `sudo
  zypper refresh` if dnf or zypper says a package doesn't match what it downloaded (#117).
- **Distribution packages know what they are:** a package built from the recipes in
  `packaging/` says `Build: distribution package (<distribution>)` in `--about`, keeps its data
  in its service's data directory without `--data-dir` (`/var/lib/ser2netweb`; FreeBSD
  `/var/db/ser2netweb`, MacPorts `/opt/local/var/db/ser2netweb`; the user's data folder stays
  in use while only it has a `config.json`, as an older package left it), and names the
  distribution's package for a missing optional feature, instead of being taken for a pip
  install (#117).
- **conda-forge recipe** (`packaging/conda-forge/`, submitted to conda-forge), built and tested
  in CI with rattler-build (#117).

### Changed
- **Web console: xterm.js 6.0.0 with `@xterm/addon-fit` 0.11.0** (from 5.5.0 / 0.10.0). The
  console's scrollbar is drawn by xterm.js: it shows while the pointer is over the console or
  while scrolling and fades otherwise, and one mouse-wheel step scrolls about 3 lines (before:
  about 6; Alt + wheel scrolls five times as fast). Typing, Shift+Tab, the hex view and
  scrolling with a finger work as before (#102).
- xterm.js and its addons are updated together: `tools/refresh_assets.py` records the upstream
  commit of each npm release and refuses an addon from another xterm.js release.
  THIRD-PARTY-NOTICES.md and the Debian copyright file name the parts of Visual Studio Code's
  base library (MIT) that xterm.js 6 includes (#102).
- **REST API 1.2.0:** `/info` lists the features `traces`, `capture` and `pools`; `GET /status`
  also has `pools`, `certificates`, `clock_steps` and `safe`, a mapping's status `waiting` and
  `link_target`, a client `listen_only`; `options.trace_until` is read-only (a PUT, PATCH or
  create ignores it); `PUT /pools` and a mapping's create / update answer `warnings` for a pool
  that listens more widely than a member. The OpenAPI document types the optional Modbus point
  keys (`min`, `max`, `allowed`, `bit`, `length`) as nullable numbers / arrays instead of
  strings (#118, #119, #120).
- The dashboard offers operators **Trace** for every mapping (a timed recording is started
  there), not only while tracing is on or files are left (#119).
- The snap is released to every channel (stable, candidate, beta and edge) for a release, so
  edge no longer keeps an older version than stable.
- Documentation: both READMEs describe the new features; docs/MODBUS-MQTT.md has MQTT version,
  Pulses and Safe values sections; docs/PRIVACY.md names timed recordings;
  docs/MIGRATING-FROM-SER2NET.md covers packing, open on connect and port pools;
  docs/SIGNING.md notes that SignPath Foundation's free program is not open to ser2netweb
  (#118, #119, #120).
- The Fedora recipe builds on EPEL 10 (RHEL 10's setuptools 69), and that build has to pass in
  CI (#117).
- The distributions' builds run the checks of the dependencies' code ser2netweb builds on
  again, naming instead of failing what only a distribution's packages do (a patched release, a
  module left out) (#117).
- CI runs `docs/REVERSE-PROXY.md`'s nginx configurations as they are, at `/` and under a path
  (#117).
- `docs/REVERSE-PROXY.md` gives the nginx block for a path in full; `docs/PACKAGES.md` says to
  run a rollback of the package repositories from `main` with the tag (#117).

### Fixed
- **Windows: a save no longer fails with "Could not save config.json"** (a 400 in the web UI)
  when config.json is open for a moment, e.g. while an antivirus scans the file just written
  or ser2netweb looks for an edit made outside it; the file is replaced as soon as it is free
  (up to 5 s).
- A mapping whose TLS key is the admin UI's is refused also when the key is a copy, or is
  written another way with another certificate (the certificates' public keys are compared).
- A note of the trace's own (`!! … bytes not traced`) is written as text in a hex trace too
  (#119).
- A serial port at a baud rate without a termios constant (250000, 74880, …) got the input
  speed 38400 on musl systems (Alpine); the input now gets the output's rate, and a port whose
  driver reports the rate it achieved is set once (#117).

## [3.0.1] — 2026-11-13
More ways to install ser2netweb, dependency ranges that distributions can meet, and fixes for
3.0.0. **Upgrading from 3.0.0:** nothing has to change, except for Docker users of the old
image name (below).

### Fixed
- **`SER2NETWEB_PORT` without `SER2NETWEB_BIND_IP` was ignored.** The port (also under its old
  name `SER2NET_PORT`) now applies on its own and keeps the bind IP `config.json` has;
  `--healthcheck` already read it that way and probed a port the server was not on. A port
  outside 1-65535 now stops the start with one line in this case too (#122).
- **Homebrew: data of 3.0.0 run by hand is found again.** 3.0.0 took the formula's install for
  a pip install; while the user's data folder has a `config.json` and
  `$(brew --prefix)/var/ser2netweb` has none, it stays the default (#122).
- A pyserial-asyncio-fast that is installed but fails to import is reported at start instead of
  being replaced silently by the built-in copy of its transport (#122).

### Added
- **Signed APT, DNF and zypper repositories** at <https://haliskilic.github.io/ser2netweb/>,
  updated with every release (`docs/PACKAGES.md`; key fingerprint
  `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`) (#109, #110).
- **Package managers:** winget (`haliskilic.ser2netweb`), Scoop (bucket
  `haliskilic/scoop-bucket`), Chocolatey, Homebrew (`brew install haliskilic/tap/ser2netweb`),
  an AUR package `ser2netweb-bin`, a snap (USB serial adapters through
  `sudo snap connect ser2netweb:raw-usb`), and a Docker Hub mirror
  `docker.io/haliskilic/ser2netweb`. ser2netweb recognises these installs, keeps its data
  where an upgrade doesn't remove it, and `--about` names the kind (#109, #111, #113).
- **Recipes for distributions**, each built and started in CI: Debian / Ubuntu, Fedora,
  openSUSE, Arch, Alpine, nixpkgs, Void, Gentoo, FreeBSD and MacPorts (`packaging/`,
  `docs/PACKAGING.md`) (#109, #114, #116).
- A built-in copy of pyserial-asyncio-fast's transport, used when that package is not
  installed, and support for Starlette 0.46 to 1.5 (#112).

### Changed
- **Docker: the image name `ghcr.io/haliskilic/ser2net` no longer exists.** Since 2026-11-13
  every pull of it fails and the 2.x images are no longer on GHCR; the image is
  `ghcr.io/haliskilic/ser2netweb` (also on Docker Hub). Change `image:` in your compose file
  or `docker run` command; the data volume is used as it is (#115, #122).
- **Dependency ranges of the Python package are wider:** the lowest versions that work
  (Debian 13, RHEL 10, Ubuntu 26.04), without upper limits. The executables, the Docker image
  and `requirements.txt` keep the tested pins; CI also runs the suite on the lowest and, weekly,
  on the newest versions (#112).
- Release pipeline: a release starts the channel workflows itself, and one that can't be
  started no longer keeps the others from starting (#110, #122).

## [3.0.0] — 2026-11-13
**ser2net is now ser2netweb.** The project was renamed to tell it apart from Corey Minyard's
ser2net, the C program that Debian, Ubuntu and Fedora package under that name: ser2netweb is an
independent Python project, not affiliated with or derived from it, that can import its
configuration files. The new name makes `.deb` / `.rpm` packages and a PyPI package possible.
Apart from the names, 3.0.0 works as 2.9.0 did: `config.json`, the data folder, the REST API
and the cluster protocol are unchanged. **Upgrading from 2.9.x:** what to do depends on how
ser2net is installed:
- **Docker:** nothing has to change: `ghcr.io/haliskilic/ser2net` gets the 3.x releases too, as
  the very same image and tags. The new path is `ghcr.io/haliskilic/ser2netweb`. The shipped
  `docker-compose.yml` now calls the service and the container `ser2netweb` and keeps the
  volume `ser2net-data`, which holds the data (a renamed volume would start an empty install);
  with it, `docker compose pull && docker compose up -d --remove-orphans` replaces the old
  `ser2net` container. Commands then name the new container
  (`docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin`).
  The image's account is `ser2netweb` with the same uid 10001, so volumes are used as they are
  (`docs/DOCKER.md` → *Upgrading from 2.9.x*) (#104, #106).

  *Note, 2026-11-13:* since that day the old image name `ghcr.io/haliskilic/ser2net` no
  longer exists and a pull of it fails; use `ghcr.io/haliskilic/ser2netweb` (3.0.0 and
  later; the 2.x images are no longer on GHCR).
- **Standalone binary installed with 2.9.x's `ser2net-install.sh`:** put `ser2netweb-linux-x64`
  (or `-arm64`), `ser2netweb-standalone.service`, `ser2netweb-install.sh` and `SHA256SUMS` of
  this release in one folder and run `sudo sh ser2netweb-install.sh`. It recognises the
  `ser2net.service` that 2.9.x installed by its content, never by its name, stops and disables
  it, moves `/var/lib/ser2net` to `/var/lib/ser2netweb` for the new user `ser2netweb`, keeps
  the `--listen` address and your drop-ins, and removes the old unit and binary once
  `ser2netweb.service` answers; if a step fails, it prints how to go back. It never touches
  another `ser2net.service` (the classic daemon's) or a `/usr/local/bin/ser2net` that isn't
  2.x's, and it refuses, changing nothing, when `/var/lib/ser2netweb` already holds data or
  `/var/lib/ser2net` is a mount point. The user `ser2net` stays unless you add
  `--remove-old-user`, and even then while something else uses it. To use the `.deb` / `.rpm`
  package afterwards, run `sudo sh ser2netweb-install.sh --uninstall` (the data stays) and
  install the package: it never moves a 2.9.x install itself (#104, #106, #107).
- **Source checkout under systemd** (`/opt/ser2net`, `ser2net.service`, user `ser2net`): either
  keep the old names, `sudo git -C /opt/ser2net pull && sudo systemctl restart ser2net` (the
  old unit runs `ser2net.py`, which starts ser2netweb and says so once in its log), or move it
  over:
  ```sh
  sudo systemctl disable --now ser2net
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/data /opt/ser2netweb/lib
  sudo mv /etc/systemd/system/ser2net.service.d /etc/systemd/system/ser2netweb.service.d  # only if you have drop-ins
  sudo rm /etc/systemd/system/ser2net.service
  sudo cp /opt/ser2netweb/systemd/ser2netweb.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
  ```
  Then the service is `ser2netweb` (`systemctl status ser2netweb`, `journalctl -u ser2netweb`),
  also for monitoring that checks the unit (#104, #106).
- **Template instances** (`ser2net@NAME`): once the checkout is in `/opt/ser2netweb` and owned
  by `ser2netweb` (the `useradd`, `mv` and `chown` lines above), run
  `sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py` once, then for each instance:
  ```sh
  sudo systemctl disable --now ser2net@NAME
  sudo mkdir -p /var/lib/ser2netweb /etc/ser2netweb
  sudo mv /var/lib/ser2net/NAME /var/lib/ser2netweb/NAME
  sudo mv /etc/ser2net/NAME.env /etc/ser2netweb/NAME.env  # if there is one
  sudo cp /opt/ser2netweb/systemd/ser2netweb@.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb@NAME
  ```
  Move only the `.env` files, as `/etc/ser2net` is the classic daemon's folder too; systemd
  hands each moved data folder to `ser2netweb`. After the last instance,
  `sudo rm /etc/systemd/system/ser2net@.service` (#104, #106).
- **Windows service:** from an elevated prompt run
  `ser2netweb-windows-x64.exe --install-service`, without `--service-name` or `--data-dir`. It
  takes over 2.x's `ser2net` service when it recognises it by the program it runs: it stops it,
  moves its data from `C:\ProgramData\ser2net\` to `C:\ProgramData\ser2netweb\` when it was in
  that default place and the new folder doesn't exist yet (a custom data directory stays where
  it is), installs and starts `ser2netweb` from `C:\Program Files\ser2netweb\`, and only then
  deletes the old service and its exe; if that fails, it deletes the new service, puts the exe
  and the data back and starts the old one. A `ser2net` service it doesn't recognise is left
  alone, with a note. Named services: run `--install-service --service-name NAME` for each
  first, then the default one (named services keep their names and move to the new folders).
  Check absolute paths in `config.json` that point into the old data folder (TLS files in its
  `tls\` folder are found again). Re-add the firewall rule:
  `netsh advfirewall firewall add rule name="ser2netweb" dir=in action=allow program="C:\Program Files\ser2netweb\ser2netweb.exe" enable=yes`,
  then `netsh advfirewall firewall delete rule name="ser2net"` (a named service:
  `ser2net (NAME)`, `…\ser2netweb\NAME.exe`). The service, its display name and the Event Log
  source are `ser2netweb` (`sc stop ser2netweb`) (#104, #106).
- **Environment variables** have the prefix `SER2NETWEB_` (`SER2NETWEB_BIND_IP`,
  `SER2NETWEB_PORT`, …), and the `SER2NET_*` names still work. When both are set, the
  `SER2NETWEB_*` one wins, also when it is empty. The Docker image's defaults stay
  `SER2NET_BIND_IP` / `SER2NET_PORT`, and the template unit's `SER2NET_NODE_NAME=%i`, so that
  your setting under either name wins over them (#104, #105).
- **Release files have new names** (`ser2netweb-linux-x64`, `ser2netweb-linux-arm64`,
  `ser2netweb-windows-x64.exe`, `ser2netweb-install.sh`, …), and there are no files under the
  old names: a script that downloads `ser2net-linux-x64` must change (#104, #106).
- **`--version` prints `ser2netweb 3.0.0`** and `--help` shows `usage: ser2netweb`: scripts
  that match `ser2net ` must accept the new name (#104, #105).
- **User-Agent:** webhooks send `User-Agent: ser2netweb/<version>` (was `ser2net/…`), and OIDC
  and cluster peer requests now send it too (they sent Python's default): a receiver, proxy or
  WAF that filters on it needs the new value (#104, #105).
- **Python code** that imports `app.*` must import `ser2netweb.*`; the command line's functions
  are in `ser2netweb.cli` (#104, #105).
- **Unchanged:** the cluster protocol (2.9.x and 3.0 nodes work together), the Prometheus
  metric names `ser2net_*` (dashboards and alerts keep working), the MQTT and Sparkplug B
  defaults (Sparkplug group ID `ser2net`), the RFC 2217 signature `ser2net`, the `config.json`
  keys and the data folder's files, the REST API paths, the cookie names (nobody is signed out)
  and the default e-mail sender address `ser2net@<host>` (#104, #105).

### Added
- **`.deb` and `.rpm` packages** for x86_64 and arm64 with every release
  (`ser2netweb_X.Y.Z_amd64.deb`, `ser2netweb_X.Y.Z_arm64.deb`, `ser2netweb-X.Y.Z-1.x86_64.rpm`,
  `ser2netweb-X.Y.Z-1.aarch64.rpm`): `sudo apt install ./ser2netweb_X.Y.Z_amd64.deb` or
  `sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm`. They install the standalone binary as
  `/usr/bin/ser2netweb`, its hardened unit `ser2netweb.service`, the account `ser2netweb` and
  `/var/lib/ser2netweb` (0700). Installing doesn't enable or start the service:
  `sudo systemctl enable --now ser2netweb`, then
  `sudo -u ser2netweb ser2netweb --set-password admin`. An upgrade restarts a running service;
  removing stops it and keeps the data and the account. The packages don't replace or conflict
  with the classic daemon's `ser2net` package (#104, #107).
- **PyPI package `ser2netweb`:** `pipx install ser2netweb` on any OS and CPU with Python 3.10
  or newer, or `pipx install "ser2netweb[all]"` for MQTT, LDAP, OIDC and in-process
  certificates (the extras `mqtt`, `ldap`, `oidc`, `tls`). A pip / pipx install keeps its data
  in the user's data folder, never next to the package, and can't be installed as a Windows
  service (#104, #107).
- **The default data folder follows the kind of installation:** a pip / pipx install uses
  `$XDG_DATA_HOME/ser2netweb` (else `~/.local/share/ser2netweb`),
  `~/Library/Application Support/ser2netweb` on macOS or `%LOCALAPPDATA%\ser2netweb` on
  Windows; the packaged `/usr/bin/ser2netweb` uses `/var/lib/ser2netweb`; a source checkout,
  the standalone binaries and Docker keep theirs (`data/` next to the checkout or the
  executable, `/data`). `--data-dir` and `--config` still choose another; `--help` shows this
  installation's default, and `--about` names the kind of installation (#104, #107).
- `python -m ser2netweb` runs the command line too (#104, #107).
- The READMEs, `NOTICE` and `COMMERCIAL_LICENSE.md` say that ser2netweb is an independent
  project, not affiliated with or derived from Corey Minyard's GPL-2.0 ser2net, and that the
  commercial licence covers only this project (#104, #105).
- **Release checks:** the release files must be exactly this version's `ser2netweb-*` files and
  four packages, each listed in `SHA256SUMS` and covered by the build provenance attestation,
  and every platform's SBOM must describe the same version; the PyPI files are uploaded by
  trusted publishing with PyPI's attestations (#104, #106, #107).

### Changed
- **The project is called ser2netweb** (it was ser2net up to 2.9.x): the web UI, `--version`,
  `--about`, `--help`, the logs, notifications, the OpenAPI title and the docs use the new
  name, and the repository is github.com/haliskilic/ser2netweb (the old links redirect) (#104,
  #105).
- **Start script `ser2netweb.py`:** a source install starts with `python3 ser2netweb.py`, as
  `start.sh` / `start.bat` and the Docker image do. `ser2net.py` keeps working and runs the
  same, so existing units, Windows services and scripts need no change; a server started with
  it says so once in its start-up log (#104, #105).
- **Environment variables `SER2NETWEB_*`**, with the old names still read; the READMEs have a
  table of them (#104, #105).
- The Python package is `ser2netweb` instead of `app` (the command line is
  `ser2netweb/cli.py`), and the PyInstaller spec is `ser2netweb.spec` (#104, #105).
- Notifications start with `ser2netweb <name>:` and e-mails come from `ser2netweb <name>`,
  signed `ser2netweb <version> on <host>`; filters that match `ser2net` still match, and the
  default sender address stays `ser2net@<host>` (#104, #105).
- New self-signed certificates have the CN `ser2netweb`, new two-factor enrolments the issuer
  `ser2netweb`, and exports download as `ser2netweb-mappings.json` / `ser2netweb-audit.csv`;
  existing certificates and authenticator entries are unchanged (#104, #105).
- **Release files `ser2netweb-*`:** `ser2netweb-linux-x64`, `ser2netweb-linux-arm64` and
  `ser2netweb-windows-x64.exe` with their `.cdx.json` and `.THIRD-PARTY-LICENSES.txt`,
  `ser2netweb-install.sh` and `ser2netweb-standalone.service` (#104, #106).
- **systemd units `ser2netweb.service`, `ser2netweb@.service`,
  `ser2netweb-standalone.service`** and `ser2netweb.service.d/notify.conf`: they run as the
  user `ser2netweb`, from `/opt/ser2netweb` (source) or as `/usr/local/bin/ser2netweb` with
  `/var/lib/ser2netweb` (binary); instances keep their data in `/var/lib/ser2netweb/<name>` and
  read `/etc/ser2netweb/<name>.env`. They no longer share the unit name and account of the
  classic ser2net daemon (#104, #106).
- **`ser2netweb-install.sh`** installs as above, moves a 2.9.x binary install over, and refuses
  to hide a packaged `ser2netweb.service` unless `--replace-unit` (#104, #106, #107).
- **Windows service `ser2netweb`**, installed in `C:\Program Files\ser2netweb\` with its data
  in `C:\ProgramData\ser2netweb\`; `--install-service` moves 2.x's `ser2net` service over, and
  `--uninstall-service` also finds it (#104, #106).
- **Docker image `ghcr.io/haliskilic/ser2netweb`**, also published as the same image and tags
  under `ghcr.io/haliskilic/ser2net`; the account in the image is `ser2netweb` (uid 10001), and
  the example compose service and container are `ser2netweb` (#104, #106).
- Messages, the Settings page and the docs name the new units, service, folders and image
  (`systemctl reload ser2netweb`, `sc stop ser2netweb`, `journalctl -u ser2netweb`,
  `docker exec ser2netweb …`) (#104, #106).

## [2.9.0] — 2026-11-12
The fixes for 2.8.0 that 2.8.1 left for this release, with the features they brought:
two-factor sign-in, named API tokens, reloading `config.json` without a restart, settings for
reverse proxies and for several instances on one machine, retention, more Modbus data types,
MQTT client certificates, listeners for IPv4 and IPv6. **Upgrading from 2.8.x:** `config.json`
and `data/` are used as they are; the start-up log notes each stored value this version reads
differently. Several fixes change behaviour on purpose. Check what applies to you (from 2.8.0
or older, read the 2.8.1 notes too):
- **Reverse proxy on the same machine:** list it as `127.0.0.1` under **Settings → Reverse
  proxy → Trusted proxies** (or `SER2NET_TRUSTED_PROXIES`; `FORWARDED_ALLOW_IPS` still works).
  `X-Forwarded-For` / `-Proto` are no longer believed from any local connection, so otherwise
  every user shows as 127.0.0.1 and all share one sign-in limit. A plain-HTTP proxy that
  rewrites `Host` must pass `X-Forwarded-Host`, or forms get 403 (`docs/REVERSE-PROXY.md`).
- **Stricter checks when a mapping is saved** (form, REST API, import, cluster edit, and a
  reload for the mappings it changes): two enabled mappings on one broker can't share MQTT
  command topics (`/set`, `/tx`), a client ID or a Sparkplug B edge node, and a disabled
  mapping that would clash can't be started; one serial port can't be used under two spellings
  (`COM3`, `com3`); a plain MQTT base topic or point name can't hold `+`, `#` or a null
  character (stored, it keeps MQTT off), and no point may be named `status` or `<point>/set`;
  no mapping may use the admin UI's address and port; TLS and MQTT TLS files must load, a
  disabled mapping's too; Modbus point values must have the right type; protective and
  only-true switches (below) take JSON booleans, not text. A stored mapping that breaks a rule
  still loads, with a note at start-up, but its next edit (a REST GET → PUT too) must fix it.
- **Text in `config.json` is read as its setting's type:** numeric text (`"9600"`) is
  converted, `"enabled": "false"` leaves the mapping stopped and `"writable": "false"` makes
  the point read-only. A switch that turns something on only when it is JSON `true`
  (`dual_stack`, `udp_broadcast`, `disconnect_without_device`, `poll_with_clients`, MQTT
  `tx_enabled`, `proxy_hsts`, `email_separately`) reads text as off; a protective switch
  (`read_only`, `tls`, `require_login`, `tls_verify`, `start_tls`, `mask_personal_data`, MQTT
  `tls_check_hostname`) reads text as on unless it is empty. A number that can't be read, a
  Modbus point's unit, address or scale included, takes its default. The start-up log notes
  each case. An `allowed_client_ips` list with no usable entry admits nobody instead of
  everyone.
- **Modbus gateway:** a reply that doesn't answer its request (function code, byte count, the
  exact echo of a write) gives the master exception 0x0B, so a slave that miscounts, doesn't
  echo FC5/FC6 exactly or answers reads of unit 0 stops working through it. A broadcast write
  (unit 0) is answered with its echo after 200 ms, a read of unit 0 gets 0x0B at once, and poll
  points on unit 0 aren't polled; a Modbus/TCP frame without a function code closes the
  master's connection.
- **Start no longer restarts a running mapping** (nor does an unchanged `PUT`): scripts that
  used `start` to resend the open string or reload a certificate must use `restart`.
- **A telnet BREAK now reaches the device** (PuTTY's *Special Command → Break*; it was
  dropped): a 0.25 s serial BREAK on telnet and RFC 2217 mappings that aren't read-only.
- **USB identity binding:** while its adapter is unplugged, a bound mapping shows
  `device missing` instead of opening another adapter that took its port name.
- **TLS mappings:** connect-out TLS now presents the configured certificate and key, which a
  server that rejects untrusted client certificates may refuse (clear them; they are optional
  for connect-out now). An encrypted key no longer asks for its pass phrase at the console: set
  the key password (`network.tls_key_password`; Settings → Admin TLS for the web UI), or it
  fails with the reason in all.log.
- **`kick_old_user` no longer evicts priority clients:** a newcomer replaces the oldest
  non-priority client and is refused while only priority clients are connected.
- **SIGHUP reloads `config.json`** instead of stopping ser2net: stop it with SIGTERM. A hand
  edit made while ser2net runs is noticed: apply it with *Reload config.json* in Settings,
  `ser2net --reload` or `systemctl reload ser2net` (a save before that keeps it in `backups/`).
  A reload is checked like an edit: a file that can't be read, or a change in it that an edit
  would refuse, changes nothing (all.log says why).
- **Imports:** a classic `ser2net.yaml` / `ser2net.conf` goes through the preview only (a
  one-step POST gets 400); merging one again keeps what was set up here since; `ipv6n4`
  accepters come in on IPv4 and IPv6; `flock` / `uucplock` come along, so an imported mapping
  refuses a port another program has locked. A JSON merge keeps the current value of a setting
  the file doesn't have (it was reset to its default).
- **Sign-in:** 10 failures in 15 minutes, from any address, give that user name HTTP 429 until
  they expire. Password hashes get a higher scrypt cost (a sign-in takes about 5 times the
  CPU), each renewed at its account's next sign-in: **if you go back to 2.8.1 or older**, those
  accounts need a new password there (`ser2net --set-password NAME` on 2.8.1; on 2.8.0 and
  older a `config.json` from `backups/` made before the upgrade).
- **The event loop watchdog is on by default:** when the event loop hasn't run for 90 s,
  ser2net writes every thread's stack to `data/hang.log` and exits with code 70 for systemd,
  the Windows service or Docker's restart policy to start it again. A machine that slept or a
  paused container doesn't count. `SER2NET_LOOP_WATCHDOG` sets the limit (0 = off).
- **Traces pause below 256 MB free** on the data disk (5% of a larger disk, at most 1 GB) and
  go on by themselves. The first start deletes the trace files of mappings that no longer
  exist, also another configuration's in a shared data directory, and logs how many.
- **New files are owner-only** on Linux and macOS (umask 077: logs, the audit log, traces): in
  a data directory that isn't private, another account (a log shipper) can no longer read them.
  Docker's `/data` is 0700 from the start. A `--config` file's folder that holds other files
  keeps its permissions (it was made 0700).
- **IPv6:** `::` takes IPv6 clients only, on every OS (a UDP mapping on `::` stored by an older
  release keeps doing what it did); the new *All interfaces (IPv4 + IPv6)* takes both. A bare
  `0.0.0.0` or `::` in a client list matches both families. Per-address limits count an IPv6
  /64 as one address: raise `admin_ui.max_connections_per_ip` for a large IPv6 LAN.
- **Admin UI:** a UI that can't listen (port taken, address not up yet) no longer ends ser2net
  with exit code 3: the mappings run and the UI retries. It listens before the mappings start,
  so check `/healthz`, not a bare TCP connect.
- **systemd:** copy the new `systemd/ser2net.service` to `/etc/systemd/system/` and run
  `systemctl daemon-reload`: it starts on a fresh install, allows netlink, turns a denied
  system call into an error and has `ExecReload`, which would end a ser2net before 2.9.0.
  `systemctl reload` works with all three units, the new `ser2net@.service` (several instances)
  and `ser2net-standalone.service` (the Linux binaries, installed by `ser2net-install.sh`)
  included. Optional: the drop-in `ser2net.service.d/notify.conf` (`Type=notify`; remove it
  before going back).
- **Docker:** add `init: true` and `stop_grace_period: 30s` to your compose file
  (`docker run --init --stop-timeout 30`). `:2.9` and `:latest` are rebuilt weekly when the
  base image changes (an auto-updater then restarts the container); pin `:2.9.0` to avoid that.
- **Scripts that use the web UI:** Settings forms answer `303` to `/settings#<section>` (`400`
  when refused; both were 200; a save that switches admin TLS on or off answers `200` with the
  page itself, as the scheme changed), and a new API token or cluster key is on the page that
  follows: follow redirects with the cookie jar (`curl -L -b jar -c jar`). Without a session a
  page redirects to `/login?next=<page>`, and `/metrics` answers 401 to clients that aren't
  browsers. A dashboard bulk action that can't change a mapping answers `400` with the reasons,
  after doing the others. The CSRF token changes at each sign-in and sign-out; on ports other
  than 8080 and over HTTPS the cookies have new names (nobody is signed out, but going back to
  2.8.1 costs one sign-in there). Console WebSockets close with a code (4001–4004, 1013). The
  UI's own endpoints (`/api/status`, …) changed: use `/api/v1`.
- **REST API:** a refused change answers `400 {"error": "validation"}` (start and restart gave
  500), a `config.json` that can't be written `500 {"error": "save_failed"}`, other errors
  `500 {"error": "internal"}`; answers carry `"changed"` and may carry `warnings`.
- **Logs:** times carry their UTC offset (`2026-11-06 12:00:00+03:00`), IPv6 peers read
  `[addr]:port`, control characters become spaces, and a repeated error is logged once and then
  summed up. all.log gains a line per REST API request (except the polls), one per refused
  `/metrics` scrape (once a minute per address and status), an `import warning:` line per
  import warning and the library warnings that went to stderr. Check log shipper patterns and
  scripts that count lines.
- **Notifications:** failed SSO sign-ins send *Failed sign-in*; a second connection from one
  host within the repeat interval isn't notified; the test message is wholly in the
  notification language (English with *auto*).
- **MQTT and Sparkplug B consumers:** `.../set/result` comes at QoS 1, in JSON for a JSON
  `/set`, and reads `error: no reply from unit N within T s` instead of
  `error: modbus exception 0x0b`. Sparkplug B sends a DDEATH for a unit that stops answering,
  stamps metrics with their read time, sends `bdSeq` as Int64, continued across restarts, and
  follows each DCMD with a DDATA.
- **LAN cluster:** mixed versions work (the fleet view tags older peers and offers them only
  the actions and settings their version has), but an edit between two nodes before 2.9.0 still
  loses settings such as the MQTT client ID: upgrade every node (README → *Upgrading a
  cluster*).
- **Windows:** serial writes are paced to the line (8 KiB per port at the driver); if a virtual
  COM driver (com0com, say) misbehaves, `SER2NET_WINDOWS_SERIAL=pyserial` restores the old
  write path. `--install-service` exits 1 when the service fails to start.
- **Source installs:** the first start after an upgrade refreshes `lib/` offline, so 2.8.1's
  manual `pip install --target lib` step isn't needed, and refuses a bundled wheel whose
  checksum differs; pip and Python 3.10 or newer are required. Under `ser2net@.service` the
  instances share one `lib/` and don't refresh it: run
  `sudo -u ser2net python3 /opt/ser2net/bootstrap.py` after each upgrade.
- **Going back to 2.8.x:** copy `data/` first. Older versions drop named API tokens, two-factor
  sign-in, `dual_stack`, the per-mapping TLS checks, MQTT TLS files, retention and the new
  Modbus point keys at their next save, and can't poll the new Modbus types (README → *Going
  back to an older version*). Put back that version's systemd unit (2.9's `ExecReload` would
  end it) and remove `notify.conf`.

### Security
- **Changes another site's page makes the browser send are refused:** a POST, PUT, PATCH or
  DELETE gets 403 when `Sec-Fetch-Site`, or an `Origin` that isn't the UI's address (port
  included), says so, before the CSRF token is checked: a page on another port of the same host
  could plant one. The token is renewed at every sign-in and sign-out; htmx runs without
  `eval`; the CSP adds `base-uri 'none'`, `form-action 'self'`, `object-src 'none'` (#60).
- **Secrets stay out of the browser:** pages are sent with `Cache-Control: no-store` (Back
  after a sign-out showed a new API token again), stored passwords (MQTT broker, MQTT client
  key, TLS key) are no longer written into the mapping form (blank keeps them), and password
  managers no longer fill the sign-in into the MQTT, LDAP, OIDC, SMTP, webhook and cluster key
  fields (#60).
- **`X-Forwarded-For` is believed only from trusted proxies:** any connection from 127.0.0.1 or
  ::1 (a local user, an SSH tunnel) could choose the address the sign-in limit and the logs
  see. Cookies are Secure whenever the browser used HTTPS, through a TLS proxy too (#79).
- **Sign-in limits hold:** concurrent wrong sign-ins from one address got past the 8 password
  checks per 5 minutes; an attempt is now counted before its check. Failures are also limited
  per user name, a wrong current password in *Change your password* counts, a name without an
  account takes as long as a wrong password, and hashes use scrypt N=2^14, r=8, p=5 (#59).
- **An allow-list with no usable entry refuses every client.** An `allowed_client_ips` of only
  host names or ranges (a hand edit) admitted everyone, Modbus writes included (#53).
- **Source installs no longer keep an earlier release's packages:** `lib/`, which `git pull`
  doesn't touch, kept 2.7's starlette and anyio with their advisories; the first start after an
  upgrade refreshes it and keeps packages you added (#51).
- **Per-mapping TLS can check the other side:** connect-out TLS checks the server against a CA
  file (`network.tls_ca`) or pinned SHA-256 fingerprints (`network.tls_fingerprint`), else it
  only encrypts; a TCP-server or Modbus-gateway listener with `network.tls_client_ca` admits
  only clients with a certificate from that CA (#65).
- **Log lines can't be forged:** line breaks, terminal escapes and other control characters in
  mapping names, directory user names or device text are written as spaces in all.log, stdout
  and the mapping logs (#69).
- **Consoles and hex views are limited:** any signed-in user (open access: any visitor) could
  open any number and slow every bridge. Now 4 per account (open access: per address) and
  mapping, 16 per mapping, 64 in all; one taking nothing for 30 s is closed (#74).
- **Builds and releases:** GitHub Actions are pinned to commit SHAs, files are attested and
  attached in separate jobs, builds install hash-locked dependencies,
  `vendor/wheels/SHA256SUMS` records the offline wheels; the self-signed certificate fallback
  runs `openssl` by its full path, and webhooks go only to `http(s)` URLs (#81, #82, #83).

### Fixed
- **Serial ports at baud rates without a standard constant (250000, 74880, …) open again** on
  Ubuntu 26.04, Fedora 43 and later with the Linux executables (glibc 2.42) (#48).
- **Stopping never waits for a device that takes no data**, and shutting down has time limits
  (15 s for the mappings, 3 s for an MQTT broker); a stop during start-up is no longer lost; a
  client that reads nothing is cut off 5 s after its session ends (#48).
- **Windows: serial writes wait for the device** as on Linux instead of filling the driver's
  queue without limit, and idle ports cost less CPU (#48).
- **Serial ports say what is wrong:** refused settings, RS-485 or RTS/DTR settings a port
  doesn't take, `device missing` while the device is gone; the same error is logged once, not
  at every retry. A re-plugged adapter opens at once, RTS/DTR `off` no longer pulses at open on
  Windows, and a serial↔serial bridge no longer resets the other board at each retry (#48,
  #63).
- **USB identity binding opens the configured adapter among identical ones** (CH340, PL2303,
  FT4232H channels), never another that took its port; an unknown `match` key no longer matches
  every port; `com3`, `COM3` and `\\.\COM3` are one port (#62).
- **A listener retries** an address not up yet or a port in use (at most 30 s apart, without
  pulsing DTR/RTS); the admin UI starts first, so a mapping on its port no longer restart-loops
  it; connection limits and `kick_old_user` hold for clients that arrive together. A mapping
  now listens before it opens its device, so a taken port fails without touching the device;
  what a client sends in the moment before the device is open is dropped (#61).
- **IPv6:** a mapping can listen on `::1`, a bare `0.0.0.0` or `::` in a client list matches
  every client as documented, addresses next to a port are in brackets, and classic `ipv6n4`
  accepters import for both families (#64).
- **TLS files:** an encrypted key no longer stalls ser2net at a console prompt; saving a TLS
  mapping, a disabled one too, checks that its files load; connect-out presents its certificate
  when the server asks; a moved or restored data directory finds its `tls/` files (#65).
- **Telnet and RFC 2217:** setting changes wait for the data before them, flow control is one
  mode at a time, ignored requests are answered, a BREAK left on ends with its client (#89).
- **Modbus RTU replies are no longer cut short** by USB adapters (FTDI's 16 ms latency timer)
  or the Windows executable's clock: a reply ends at the length its header gives, stale bytes
  are skipped (`ser>drop` in the trace), a late reply never goes to the next request, the
  timeout starts once the request has left, and a request on the bus when the port goes away
  gets 0x0A (#50).
- **Sparkplug B: a Modbus unit that stops answering gets a DDEATH** after 3 polls and a DBIRTH
  when it is back, and is polled one point per cycle; no DDATA before the NBIRTH; metrics carry
  their read time; `bdSeq` survives restarts (`data/sparkplug-bdseq.json`) (#55).
- **MQTT: `<topic>/status` reads `online` after every connect** (Home Assistant showed working
  bridges offline); connection problems are logged; a stop no longer freezes ser2net while the
  broker doesn't answer; QoS 1/2 backlogs stop at 10,000 messages per mapping (#56).
- **MQTT writes are made one at a time, in order and bounded** (32 waiting, 10 s at most); a
  stop answers every write; oversized commands and values nested too deeply are refused (on
  Python 3.14 such a value stopped the gateway's writes); a write is no longer followed by the
  value read before it (#57).
- **Two mappings can no longer share MQTT command topics, a client ID or a Sparkplug B edge
  node** (one command could switch equipment on two lines), and a **Copy** gets its own name,
  base topic and edge node ID, no client ID and a free port (#58).
- **Modbus points JSON:** invalid JSON is reported with its line and column and keeps what was
  typed; a misspelt key or a value of the wrong type is refused naming the point
  (`"writable": "false"` opened a write path); Turkish names are shown as written (#73).
- **Operations on one mapping take turns** (two at once could leave a runner holding the port
  until a restart), and **changes are all or nothing**; starts and stops no longer push out the
  50 configuration backups; a backup saved with the clock behind is kept (#52).
- **Configuration values are read as their setting's type**, and one that can't be read is
  refused with its path instead of a 500 that left the change in memory; an import file nested
  deeper than 64 levels is refused with a clear message (#53).
- **Editing a mapping keeps what the form doesn't show:** the MQTT client ID (now a field), the
  USB identity after a refused form, the settings of hidden blocks, banners with line breaks,
  RS-485 delays; also for fleet-view edits from older nodes (#54).
- **Traces:** downloading one that is being written no longer breaks off; one that can't be
  written pauses, says why (`trace_error`) and retries; the log files of mappings an import or
  a restore removed are closed at once (#59, #67).
- **The hourly log trim no longer reads each log into memory** (1 GB for a 100 MB log) nor
  drops recent lines after a clock jump; refused connections are logged once a minute (#68).
- **A console window no longer stops forwarding** (a click into a Windows console held every
  mapping); the web server's errors and library warnings reach all.log; the Windows service
  keeps its errors in `service.log` and the event log (#66).
- **A step of the system clock no longer changes uptime, connection times, the peer list or
  which client is kicked**; self-signed certificates are backdated by a day (#71).
- **Re-importing a classic ser2net file no longer undoes what was set up since** and never
  widens a bind IP or an allow-list; open and close strings with a byte of 0x80 or more come in
  disabled; framing words, class defaults, `\o` and `\\` are read as ser2net reads them (#72).
- E-mail for a mapping whose name holds a line break is sent again (#69). The READMEs' full
  reset leaves nothing behind, and `--uninstall-service` names what it keeps (#70).
- **The dashboard shows failed actions** (a saved mapping that doesn't start too) **and ended
  sessions**, asks before unsaved form changes are lost, scrolls panels into view, keeps the
  keyboard focus and ignores double clicks; a page left open while you signed in again
  elsewhere still saves (it gets the new CSRF token in an `X-CSRF-Token` header) (#49, #60).
- **The dashboard no longer redraws its table every 2 s** (on the event loop every bridge uses,
  losing selections and clicks); **bulk actions act only on the ticked rows shown**; the light
  theme's colours are readable (#75).
- **Settings forms no longer post again on a reload** (which made another API token), TR / EN
  works after a save, and a refused form keeps what was typed (#76).
- **Searches find Turkish names in any letter case** ('istanbul' finds 'İstanbul'), names sort
  naturally (COM2 before COM10), SMTP credentials and webhook URLs may hold Turkish letters,
  and a mistyped number is refused naming the field (#77).
- **Consoles work behind a reverse proxy that rewrites `Host`** (#78), reconnect after their
  mapping restarts and say why they ended; a Modbus gateway's opens read-only (#74).
- **Instances under one host name no longer sign each other out:** cookies on ports other than
  8080 carry a tag of the port, `__Host-` over HTTPS (#80).
- **Hand edits of `config.json` are no longer overwritten without a word** (a save keeps them
  in `backups/`); SIGHUP no longer ends ser2net; a pending TLS change no longer breaks cookies
  or the Docker health check; a restore restarts only what it changes (#75, #90).
- Passwords with decomposed accents or no-break spaces match (NFKC), and a client that keeps
  reconnecting no longer uses up the notification budget (#59). A form with a file part gets
  400, not 500 (#81). A blank SSO redirect URI works behind chained proxies (#79).
- **The systemd unit starts on a fresh install** (it stopped with status 226/NAMESPACE), lists
  the LAN addresses again, IPv6 too, and fails a denied system call instead of being killed;
  the dashboard says why the system refused a listener's port (#51).
- **Offline source installs work on ARM Linux, macOS, Alpine and ARM Windows**; missing pip or
  old Python is explained; **ser2net only makes its own data directory private** (#85).
- The SBOMs give SPDX license ids and list the native libraries; a build with
  `pyinstaller ser2net.spec` alone has the `--licenses` text again (#83).

### Added
- **Two-factor sign-in (TOTP) for local accounts** with any authenticator app;
  `ser2net --set-password NAME` turns it off. **Named REST API tokens**, each viewer or
  operator with an optional expiry, next to the existing token (#88).
- **REST API:** `PATCH /api/v1/mappings/{id}` (JSON merge patch), `POST /api/v1/import`
  (atomic, merge or replace, `dry_run=true`), `GET /api/v1/metrics` with a token,
  `GET /api/v1/info`; `ETag` / `If-Match` (412) on mappings, `Location` on create,
  `connected_s` and `connected_at` per client, settings that do nothing in `warnings`; API
  version 1.1.0, OpenAPI for every route and field (#52, #53, #54, #75, #88).
- **Reload `config.json` without a restart:** `systemctl reload` (all three systemd units),
  `kill -HUP`, `ser2net --reload` (Windows service and containers too) or Settings; unchanged
  mappings keep their clients. **Admin TLS without a restart:** a certificate saved or
  generated in Settings, an encrypted key with its key password too, applies to new connections
  at once, and a reload reads renewed ones (certbot `--deploy-hook "systemctl reload ser2net"`)
  (#90).
- **Modbus:** `word_order`, `int64` / `uint64` / `float64`, `string` and register bits; opt-in
  block reads; a gateway unit map (`255=1, 0=1`); `min`, `max`, `allowed` and write-only
  points; a field editor and **Read these points now**; the response timeout in the form; each
  unit's state in the status, `/metrics`, the dashboard and notifications (#50, #55, #57, #73).
- **MQTT:** a CA file (each certificate in it trusted), a client certificate (mutual TLS) and a
  host name check per mapping, relative paths in the data directory; the connection state in
  the status, the dashboard and `/metrics`; *Retain the data*; JSON values with read time and
  quality; JSON `/set` requests with an id; a unit status topic; a Sparkplug B **primary host
  ID**; a DDATA after each DCMD (#55, #56, #57).
- **Device server:** telnet BREAK, and *Send BREAK* in the console; *Disconnect clients while
  the serial device is unavailable*; UDP targets for the device's output; MQTT for serial
  mappings (line end, writes on `<topic>/tx`, a poll string); the RFC 2217 signature (#89).
- **IPv4 and IPv6 on one listener** (*All interfaces (IPv4 + IPv6)*, `"dual_stack": true`), for
  the admin UI too (`SER2NET_BIND_IP=*`) (#64).
- **Connect-out link status** on the dashboard, in `/api/v1/status`, `/metrics` and the fleet
  view, with `link_lost` / `link_back` notifications (#61).
- **Serial ports:** a typed device path, every port of a Linux kernel serial driver (i.MX,
  Jetson, Zynq, …) and `/dev/serial/by-path` names; why a port can't be opened (the device's
  group, who has it), also as an English sentence in the `hint` of `/api/v1/status`, which says
  too why the system refused a listener's port; ports of the kernel console, a login prompt or
  ModemManager are marked; opt-in `TIOCEXCL` and UUCP lock checks (#51, #62, #63).
- **Monitoring:** a no-data alarm per mapping; notifications for a cluster node offline or
  back, ser2net started and the data disk almost full; `/metrics` with HELP / TYPE, mapping
  state, build info, disk, trace and log sizes and the event loop's lag; an optional systemd
  `Type=notify` drop-in (#66, #68).
- **Retention:** Settings → Retention can delete traces, logs, the audit log and backups older
  than a number of days (off by default); the Trace panel deletes trace files (#67, #68).
- **Privacy:** `docs/PRIVACY.md`; deleting backups and a deleted account from them; a sign-in
  notice; *Leave out personal data* and one e-mail per recipient for notifications;
  `SER2NET_LOG_STDOUT=off`; a choice of which web UI requests all.log records (#70).
- **Audit log:** console sessions that wrote to a device, failed SSO sign-ins, exports, refused
  REST API tokens; a **CSV for Excel** export (#69, #77).
- **Reverse proxy:** Settings → Reverse proxy with *Public URL* (`SER2NET_PUBLIC_URL`, also for
  serving under a path), *Trusted proxies* and HSTS through the proxy; Admin TLS → HSTS
  max-age; the SSO redirect URI to register is shown; `docs/REVERSE-PROXY.md` (#78, #79).
- **Several instances on one machine:** *Name of this instance* (`SER2NET_NODE_NAME`) in
  notifications, the fleet view and the browser tab; `systemd/ser2net@.service` (#80).
- **Fleet view and edits:** nodes report their version and capabilities; a peer gets only the
  actions it supports, and a 2.7.1 or 2.8.x node's form only the settings it keeps; a mapping
  form opened before the mapping changed is refused and shown again with your values (#54).
- **Clock:** a start-up warning when the clock reads earlier than the newest backup; the server
  time and the admin certificate's validity in Settings (#71).
- **Dashboard and Settings:** *Select all shown*; confirmations before bulk actions, stops with
  clients connected and other destructive buttons; a result for each action; screen reader
  regions; *Change the role only* for the API token; Copy buttons (#49, #75).
- A console text encoding per mapping (ISO-8859-9, Windows-1254, CP857, …) (#74); an import
  preview that shows each mapping as it will be (#72) and says that a classic `openstr` goes
  out once per port open and which listening ports below 1024 ser2net can't use (#87);
  `written_by` in `config.json` (#53); classic `ssl(clientauth,CA=…)` imports with its CA file
  (#65).
- **Installing:** `ser2net-install.sh` and `ser2net-standalone.service` with every release; a
  Docker image for `linux/arm/v7`; `SER2NET_LOW_PORTS=1` for ports below 1024 in Docker;
  `SER2NET_WINDOWS_SERIAL=pyserial` (#48, #51, #85).
- **Every page names the licence and links the source code**; signed-in pages add the version
  and a *Licences* page with the licence texts this copy carries; `SER2NET_SOURCE_URL` points
  the link at a modified copy's source (AGPL-3.0 section 13) (#86).
- **New guides:** `docs/MODBUS-MQTT.md` (MQTT topics, Modbus points, Sparkplug B),
  `docs/MIGRATING-FROM-SER2NET.md`, `docs/SSO.md` (LDAP / Active Directory and OIDC) and
  `docs/LINUX-SERIAL.md`, linked from the READMEs, the mapping form, Settings and the OpenAPI
  document (#87).

### Changed
- **A release publishes only what passed:** its tag must match `app/__init__.py`, have a dated
  CHANGELOG section and be on `main`; the whole CI runs on it, the image is tagged only after
  its digest passed the smoke test, and a pre-release never becomes `latest`. Between releases
  the image is rebuilt weekly on an updated base (#82, #83).
- CI: one `ci-ok` gate, Python 3.14, a coverage floor, ruff's security rules, zizmor, the
  systemd units on systemd, paho-mqtt 1.6, upgrades from 2.8.0, serial stress and soak tests,
  offline first starts on ARM and macOS, a daily dependency audit (#51, #57, #81, #84, #85).
- `@xterm/xterm` 5.5.0, `@xterm/addon-fit` 0.10.0, htmx 2.0.11; static files are cached until
  they change; the image is based on `python:3.12-slim-trixie` (#83).
- ser2net's pyserial fixes live in its own classes instead of patching the library (#48);
  `bootstrap.py` always reinstalls (#51).
- A bulk action is one change: a mapping it can't change is named (`400` with the reasons) and
  the others are done. Every save keeps a backup of what it wrote, so the newest backup is
  `config.json` itself, and a save that changes nothing writes nothing (#52, #53).
- Password checks run at most 2 at a time (LDAP 4), and the thread pool has 32 threads (#59).
- The serial port list is refreshed when a port comes or goes (at least every minute) instead
  of every 2 s, without pyudev / pywin32; *Exclusive open* reads **Lock the port (flock)**
  (#62, #63).
- all.log names the REST API token of a request; fleet-view actions are audited as
  `cluster-peer:NODE/USER`; Discord no longer pings for mentions in names; `--about` hides
  account names in paths (#69, #70).
- Mappings exports are UTF-8 (#73); console traffic goes in 16 ms batches (#74); In / Out read
  B / KB / MB (#75); web UI errors are explained in the page's language (#77).
- Docs: both READMEs are checked against this release and gain an install table, a table of
  every command-line option and new screenshots in English and Turkish; with `docs/DOCKER.md`,
  `docs/WINDOWS.md` and `SECURITY.md` they cover upgrading a cluster, downgrading, several
  instances, time synchronisation, ports shared with the console or ModemManager, and
  reloading; `docs/VIRTUAL-COM.md` covers BREAK and has working Linux and Windows recipes
  (ttynvt, hub4com) (#51, #53, #54, #63, #71, #80, #86, #89, #90).
- The sign-in and first-run setup pages no longer show the version (#86).

## [2.8.1] — 2026-11-12
A security release. **Upgrading from 2.8.0 or 2.7.x:** `config.json` and `data/` are used as
they are, but several fixes change behaviour. Check what applies to you:
- **LAN cluster:** upgrade every node. *Legacy authentication* (Settings → LAN cluster, on by
  default) lets 2.8.1 nodes work with older ones meanwhile; once all run 2.8.1, turn it off on
  each node and change the key, which older versions sent in clear text. An older node that
  advertises a loopback address must be added as a manual peer.
- **LDAPS / StartTLS check the server certificate:** if this system doesn't trust the
  directory's CA (a private or AD CS CA, a self-signed certificate; common on Linux and in
  Docker), or the URI is `ldaps://<IP>` and the certificate lists only names, LDAP sign-in
  stops until you set **Settings → LDAP → CA certificate file** (`ldap.ca_file`) or use a
  listed name.
- **LDAP / OIDC:** a group setting that matched only part of a group name gives no role any
  more (a WARNING names it); a sign-in under a local account's name is refused (delete the
  local account to move someone to SSO); an LDAP and an OIDC account can't share a name any
  more (the method used last keeps it); OIDC providers must announce `https://` endpoints, and
  an OIDC sign-in in progress during the upgrade fails once ("SSO state mismatch"). Locked out?
  `ser2net --set-password NAME` creates a local admin.
- **Viewers** (and open-access visitors with the viewer role) no longer see what is sent to a
  device in the hex view, nor trace files: give the operator role to those who need them.
- **Read-only Modbus mappings** refuse writes from Modbus/TCP masters (exception 01) and from
  MQTT / Sparkplug: untick *Read-only* where they must write. A retained `/set` is no longer
  written again after a reconnect (tick *Re-apply a retained /set after every connect* to keep
  that); a JSON list on a coil's `/set` is refused; a Sparkplug DCMD switches a coil only with
  a Boolean.
- **Backup restore** keeps the current accounts, passwords, API token and cluster key unless
  you choose to restore them too (`accounts=on`).
- **First-run setup** through a host name that isn't this machine's (a reverse proxy, the
  Docker host) asks for the code in `data/setup-code.txt`; or use `SER2NET_ADMIN_PASSWORD_FILE`
  or `ser2net --set-password admin`.
- **Request bodies** over 2 MB get HTTP 413, REST API included; an import may be 16 MB, the
  sign-in, setup and sign-out forms 64 KB.
- **Windows service:** run the new exe with `--install-service` from an elevated prompt. It
  copies itself to `C:\Program Files\ser2net\` and upgrades the service in place, keeping its
  data directory, which afterwards only Administrators can change. A service left as it is
  warns if non-administrators can modify its folder.
- **One ser2net per data directory:** a second instance, or `--reconfigure` beside a running
  service, refuses to start.
- **Docker:** a setting the container rejects is logged (`WARNING: config.json: …`) and left
  off instead of stopping the start, so check `docker logs`; `config.json` is only rewritten
  when it changed; `--group-add dialout` is no longer needed; the image no longer has `tests/`,
  `vendor/` or `docs/`.
- **Monitoring:** `bytes_in` / `bytes_out` count at the device now (a one-time level change in
  `rate()` panels); failed sign-ins under unknown names are logged as `(unknown user)`, and
  several LDAP / OIDC log lines are worded differently.
- **Classic imports done with 2.8.0:** re-check those mappings' TLS, allowed IPs and direction.
- **Source installs updated in place** keep the packages already in `lib/`. With ser2net
  stopped, refresh them in the install folder:
  `python3 -m pip install --target lib --upgrade --no-index --find-links vendor/wheels -r requirements.txt`.
- **Admin UI connection limits:** the admin UI closes a connection that sends no complete
  request within 10 s (a request body must then keep coming at about 1 KiB/s) or takes nothing
  of its response for 10 s, and takes at most 64 connections per address and 256 in all (new
  optional `admin_ui.request_timeout_s`, `max_connections_per_ip` and `max_connections` in
  `config.json`, 0 = no limit). Behind a reverse proxy everyone shares one address: raise the
  per-address limit there.
- **TLS mappings:** a host not in `allowed_client_ips` is closed before the handshake, and a
  handshake must finish within 15 s; past 32 at once from one address, further connections wait
  for a slot.
- **Windows** keeps the selector event loop, which now refuses new connections near its
  512-socket limit instead of stopping; `SER2NET_WINDOWS_LOOP=proactor` opts in to the proactor
  loop, which has no such limit but is not yet soak-tested with serial devices.

### Security
- **Mapping ids are validated everywhere they enter, completing a 2.8.0 fix.** 2.8.0 said
  "Traces can no longer write outside the data directory", but the id, part of a mapping's log
  and trace file names, was not checked: through the mapping form, the cluster mapping save or
  JSON import, an operator or a holder of the cluster key could still have logs or traces
  written outside the data directory (as LocalSystem for the Windows service), add lines to the
  audit log or keep the service from starting. Ids are now 1–64 letters, digits or `_`; any
  other id is replaced with a stable one on load or import (with a note), edits apply only to
  existing mappings, and the log and trace paths refuse anything else (#42).
- **A serial port must be a device, not a URL:** pyserial URL handlers (`socket://`, `spy://`,
  …) let a mapping open a TCP connection or truncate a file instead. They are refused
  everywhere and never opened. The fleet view's edit proxy relays only validated mapping
  fields, for mappings that exist on the peer (#42).
- **The fleet view could send the cluster key to a host that isn't a node:** its proxies took
  the peer's scheme from the browser's request (a crafted link opened by an operator was
  enough), and peer calls used `HTTP(S)_PROXY` or the Windows proxy. Peers are now looked up
  among the known ones and called directly at their own address, without proxies or redirects;
  the remote edit form needs the CSRF token (#43).
- **Cluster nodes no longer send the cluster key with their requests.** It went out in clear
  text on every fleet-view refresh (TLS between peers isn't verified), and a replayed beacon
  could make a node send it to another host. 2.8.1 nodes sign requests and replies (with a time
  and a one-time nonce) and drop replayed beacons; older nodes get the raw key only with
  *Legacy authentication* on, and only at their own address. The key is no longer in the
  Settings page, weak keys are flagged, refused peer requests are audited, and copies of one
  installation, which shared a session key, are reported and can get a new identity (#43).
- **LDAPS and StartTLS check the directory server's certificate.** Any certificate was
  accepted, so whoever could intercept the connection could read users' and the search
  account's passwords and answer for the directory, groups included. The certificate must come
  from a CA the system trusts or from `ldap.ca_file` and name the host;
  `ldap.tls_verify: false` is an explicit opt-out. Referrals aren't followed over TLS (#44).
- **LDAP and OIDC group settings match whole group names.** A setting matched anywhere in a
  group DN or claim value, so `ser2net-admins-readonly`, an OU of that name or `sysadmins` (for
  `admins`) gave that role, admin included. A user whose groups no longer give a role is signed
  out at the next sign-in (#44).
- **An LDAP or OIDC sign-in can't take over a local account, or one of the other method:** an
  OIDC user named like a local account (e.g. `admin`) turned it into an SSO account with the
  provider's role, possibly leaving no admin, and LDAP and OIDC sign-ins of one name took the
  same account over from each other. OIDC also sends PKCE, accepts only `https://` provider
  endpoints, ignores e-mail addresses marked unverified and requires `exp`; LDAP names match in
  any letter case, so a demoted user keeps no role under another spelling; the SSO state cookie
  has a key of its own, so it can't pass for a session cookie (#44).
- **First-run setup only opens through this machine's own names**: a web page could claim a
  fresh install through DNS rebinding, even on 127.0.0.1. Other names need the code from
  `data/setup-code.txt` (#44).
- **Signing out ends the session on the server**; an account re-created under a deleted user's
  name no longer accepts the old cookies; LDAP / OIDC sessions end while that method is off.
  **Restoring a backup** no longer revives revoked tokens, deleted users, old passwords or
  ended sessions, and a downloaded backup leaves out the session key (#44).
- **Viewers no longer see what is sent to a device.** Since 2.8.0 the hex view showed viewers
  and open-access visitors both directions, and anyone signed in could download traces —
  including what users type, such as a password at a prompt that isn't echoed. Viewers now see
  the device's output only; traces need the operator role (#45).
- An `api_token_role` that isn't a role (`Viewer`, a typo) gave the REST API token full access;
  it now gives a read-only one, with a start-up note (#45).
- **Request bodies are limited, and failed sign-ins can't empty the audit log.** Without an
  account, one sign-in request could make ser2net hold about a gigabyte or fill the temp
  directory, and a few with huge user names pushed every other record out of `audit.log`.
  Bodies are capped (sign-in forms 64 KB, imports 16 MB, others 2 MB), long names aren't tried,
  audit fields are cut, and bursts are summed up in one record. A failed sign-in no longer
  records the typed name, often a password, unless it is an account's; earlier lines stay
  (#45).
- **Read-only Modbus mappings refuse writes.** A Read-only gateway forwarded every request of
  an allowed master, writes and slave-restart or listen-only diagnostics included, and MQTT
  `/set` and Sparkplug DCMD wrote too. Only requests known to read pass now; the rest get
  exception 01 (#42).
- **An MQTT `/set` writes only its own point:** a JSON list on a writable coil wrote up to
  1,968 coils, points not marked writable included (#42).
- **UDP mappings no longer buffer serial writes without limit:** any host (the allow-list is
  empty by default) could grow memory and stall the event loop all mappings share; the queue is
  now 64 KiB and the excess is dropped and counted. A fixed reply address can be set, since any
  allowed, or forged, source took over the device's output (#42).
- **An RFC 2217 client can't make ser2net hold an endless subnegotiation**, growing the process
  until the system stopped it: telnet and RFC 2217 subnegotiations are limited to 1 KiB (#42).
- **A classic ser2net import no longer turns protected connections into open ones.**
  `certauth`, TLS client certificates, DTLS and write-only connections came in enabled,
  unencrypted and both ways, a connection's own `remaddr` was added to the default one instead
  of replacing it, and output-only traces recorded both directions. Such connections now come
  in disabled with the reason, `ssl` keeps TLS when its files are on this host, and import
  files are limited so a crafted one can't tie up the service (#43).
- **The Windows service runs from an administrator-only location.** It ran as LocalSystem from
  wherever the exe or checkout was, so a standard user who could modify that folder (one under
  `C:\`, say) could gain SYSTEM. `--install-service` now installs into
  `C:\Program Files\ser2net\` with the data in `C:\ProgramData\ser2net\`, and refuses a
  checkout that non-administrators can modify (#46).
- **Windows: an elevated run no longer gives its account write access to the service's data
  directory.** It added a full-control entry for the account running ser2net elevated there (in
  2.8.0 already `--install-service`), so that account's unelevated programs could change the
  LocalSystem service's configuration. The service's data folder and the folders in it are
  now left as they are; a folder private to that account still gets its entry (#46).
- The Windows executable bundles OpenSSL 3.5 LTS and CPython 3.12.16 instead of the end-of-life
  OpenSSL 3.0 (#46).
- Docker: folders mounted inside `/data` (certificates, say) are no longer handed to uid 10001
  (#46).
- **Connections can no longer use up the process's file descriptors.** The admin UI kept
  connections that sent no request open without limit, and a mapping's TLS listener ran the
  handshake (60 s) before checking the allow-list, so anyone who reached those ports could,
  without an account, take the descriptors every bridge needs; on Windows, more than 512
  sockets stopped the process. The admin UI now closes a connection that doesn't send its
  request (body included) in time or takes nothing of its response, and takes at most 256
  connections, 64 per address; a TLS mapping closes a host not in its allow-list before the
  handshake, which must finish within 15 s (32 at once per address, 128 in all; more wait for a
  slot); near the open-file or the Windows event-loop limit, new connections are refused and
  logged (#42).

### Fixed
- **The Modbus gateway reopens a lost serial port**; it answered 0x0B and showed `running`
  until restarted. It reconnects like other mappings (USB identity, notifications, `/metrics`),
  masters get 0x0A at once meanwhile, and *Kick old client* and *High-priority client IPs*
  apply to it now (#42).
- **A serial device that stops taking data no longer freezes ser2net.** With CTS low, XOFF or a
  virtual port nobody reads, a write could spin the event loop (every mapping and the web UI
  stood still), and stopping the mapping or the service could hang. A write now returns at
  once, and data the device hasn't taken 2 s after its port is closed is dropped (#42).
- **Retained MQTT commands aren't written again** after a reconnect, broker restart, service
  start or save, which switched outputs unattended. A point whose name contains `/` can be
  written (#42).
- Traffic counters count at the device, once: not per client, without telnet bytes or dropped
  data, and both directions of a serial↔serial bridge (#42).
- **RFC 2217:** malformed values no longer end the session; a value the port refuses is put
  back; a client stays usable when the port is reopened; connect-out RFC 2217 waits for its
  port; telnet and RFC 2217 take far less CPU (#42).
- A port missing at start shows `reconnecting` at once; editing a connect-out or UDP mapping no
  longer resets its client buffer (#42).
- **Fleet view:** remote actions work for peers behind NAT or Docker, entered by host name or
  IPv6 address, or without a default route (they silently got 403); non-ASCII cluster keys
  work; the panel says why a peer can't be used; a node restarted with its clock behind no
  longer disappears; a mapping on a 2.7 / 2.8.0 node whose id this version wouldn't accept can
  be edited under the node's own id (#43).
- The Docker health check works with `HTTP_PROXY` set; non-ASCII cookies or CSRF tokens no
  longer cause a server error (#43).
- **Active Directory direct bind with `{username}@corp.local`** (the suggested template) or
  `CORP\{username}` reads the user's groups; such users were refused or got the default role.
  Turkish İ/I/ı/i in group names match in any case; refusals and failed searches are logged
  (#44).
- **OIDC sign-ins no longer fail when the clocks differ by a second** (2 minutes are allowed),
  and a provider's error is shown instead of "SSO state mismatch" (#44).
- Accounts named with `/`, `\`, `#`, `?` or `%` can be signed out and deleted; phones no longer
  capitalise user names; a package that fails to import is reported as such, not as "not
  installed" (#44).
- **The standalone executables show the Turkish UI again** (the 2.8.0 binaries lacked it) and
  **keep their web UI** when temp cleaners remove unpacked files: every page answered 500 after
  about 10 days on Fedora, RHEL, Debian 13 and Ubuntu 26.04 (#46).
- **A rejected setting no longer stops the start or blocks every save:** Docker restarted in a
  loop and most saves failed on any install. It is now logged, the rest runs, and a save is
  refused only for what it changes (#46).
- **Docker:** a bind-mounted `/data` written by a pre-2.8 image works; serial devices work
  where `dialout` isn't GID 20 (Fedora, RHEL); start-up errors are one line that names the fix
  (#46).
- **Serial ports and MQTT keep working with many files open.** For a descriptor of 1024 or
  above, pyserial's `select()`-based read failed silently (the mapping showed `running` but
  forwarded nothing and missed an unplug), and paho-mqtt reconnected forever. Serial reads no
  longer use `select()` and hold one descriptor per port instead of five; MQTT waits with
  `poll()`. Errors asyncio reports and a fatal error now reach `all.log` (#42).

### Added
- **UDP:** *Reply to IP / port* and *Peer timeout* (off by default); `bytes_dropped` in the
  status and in `/metrics` (#42).
- **RFC 2217:** *Restore the serial settings when the client leaves* (off by default) (#42).
- **Modbus over MQTT:** *Re-apply a retained /set after every connect* (off by default); a
  **CMD** tag, **CMD ⚠** when the broker connection lacks TLS or a user name (#42).
- **Account recovery and session control:** `ser2net --set-password NAME` and
  `ser2net --sign-out-all` (stopped or running, also via `docker exec`: a running ser2net is
  found through the data directory's lock and handed the change), a first admin from
  `SER2NET_ADMIN_PASSWORD_FILE`, *Sign out everyone*, per-user *Sign out* and *Set password*,
  *Sign out my other sessions* (#44).
- Backups: a restore preview of the access and cluster settings it changes, restoring accounts
  on request, *Only its mappings…* (#44).
- Settings → LDAP: *CA certificate file*, *Don't check the server certificate*, *Also count
  nested groups* (Active Directory) (#44).
- Settings → Users: each account's last sign-in; optional removal of LDAP / OIDC accounts
  unused for 30–3650 days (off by default) (#44).
- **Settings → LAN cluster:** *Generate a new key and save*, *Legacy authentication* and
  *auto-discovery* switches, *Give this node a new identity*, and planned key changes (the
  previous key stays valid for 7 days) (#43).
- A lock per data directory (`ser2net.lock`); a version resource and an icon on the Windows
  exe, whose `--install-service` upgrades in place; `docs/WINDOWS.md` (firewall, address,
  upgrades, SmartScreen) (#46).
- The open-file limit is raised at start (up to 65536, logged; the systemd unit sets
  `LimitNOFILE=65536`), with a warning when the mappings need close to it; `/metrics` gains
  `ser2net_open_fds`, `ser2net_fd_limit`, `ser2net_admin_connections`,
  `ser2net_tls_handshakes_in_progress`, `ser2net_tls_handshakes_waiting` and
  `ser2net_connections_refused_total`; `SER2NET_WINDOWS_LOOP=proactor` (opt-in); the mapping
  form warns when *Kick old client* is on without allowed client IPs (#42).

### Changed
- The mapping form hides Connect banner, Close-on and Client buffer for Modbus gateways, which
  don't use them (#42).
- Plain-MQTT register values may be decimal, `0x` hex, a fraction or an exponent (`0o`, `0b`
  and `_` are refused, `010` is decimal); an empty command message is ignored (#42).
- A failed TLS handshake (mapping or admin UI) is logged, at most once a minute (#42).
- The cluster panel caches peer answers for 4 s; a manual peer must be an IP address or host
  name; a blank key field keeps the key (#43).
- Log and audit lines name the account, not the typed name; new audit actions
  `ldap_login_denied`, `oidc_login_denied`, `user_expired`, `users_expiry`, `console_open`,
  `hex_view_open` (once per account, mapping and kind in 5 minutes, then summed up) (#44, #45).
- The Docker image holds only runtime files and license texts (3.3 MB smaller);
  `docker-compose.yml` publishes port 4001, caps the log and drops `group_add` (#46).
- CI runs the LDAP / OIDC tests with their packages and checks every route against one access
  matrix (#44, #45).
- Dependencies updated: click 8.5.1; paho-mqtt 2.2.0 and authlib 1.9.5 in the executables and
  the Docker image (#41, #46).
- Docs: broker ACLs as the authorization for MQTT commands, cluster authentication and key
  changes, LDAP over TLS, account recovery and what each role sees (READMEs, `SECURITY.md`,
  `docs/DOCKER.md`); new `docs/WINDOWS.md` (#42–#46).

## [2.8.0] — 2026-11-04
Upgrading from 2.7.x needs no change: `config.json` and `data/` are used as they are, and the
first configuration change keeps the old `config.json` in `data/backups/`. A trace path in an
old config becomes a file name under `data/traces/` (the start-up log says so); the Docker
image takes over a `/data` volume written by the old root image on its first start.

### Security
- **Traces can no longer write outside the data directory.** A mapping's trace was a free
  file path, so an operator (not only an admin) could have raw network bytes appended to
  any file the service may write — `config.json`, a startup script; as root in Docker.
  Traces now always go to `<data>/traces/<mapping id>-<file name>`; a path in an older
  config keeps only its file name, and the move is logged at start-up (#29).
- **starlette and anyio are updated past known vulnerabilities.** 2.7.x pinned starlette 1.2.1
  and anyio 4.13.0, which are affected by GHSA-82r6-8w77-94w6 (anyio, critical),
  GHSA-82w8-qh3p-5jfq (starlette, high: form size limits were not applied to URL-encoded
  bodies, which the public sign-in page accepts), GHSA-5p39-cfhj-2xmp (anyio, medium) and
  GHSA-jp82-jpqv-5vv3 (starlette, low). 2.8.0 updates both (see Changed) (#28).
- The Docker image runs as an unprivileged user (uid 10001) instead of root. A `/data`
  volume written by an older image is taken over automatically on the first start (#29).
- Audit records can't be forged with control characters in a user-supplied name (#29).

### Fixed
- The session lifetime setting (`session_timeout_s`) now takes effect; it was stored but
  sessions always lasted 8 hours. Settings → Web UI access → Session lifetime (#29).
- Writing a trace no longer blocks the event loop (a writer thread batches and flushes);
  trace files rotate at a size limit (default 10 MB, 3 old files kept) (#29).
- The Docker HEALTHCHECK no longer reports a fresh container unhealthy while it waits for
  the first-run setup (`/healthz` answers then too) (#29).

### Added
- **Turkish web UI** next to English: TR / EN in the top bar (remembered per browser), else
  the browser's language or the admin's default (Settings → Web UI access), which notifications
  use too. Logs, the audit log and the REST API stay English (#32).
- **Bind a mapping to a USB device's identity** (VID:PID + serial number) from the mapping
  form, so re-plugging an adapter as another `ttyUSB*` / `COM*` keeps the mapping working;
  the port list shows Linux `/dev/serial/by-id` names (selectable) and hides the kernel's
  placeholder `ttyS` ports that have no hardware (#31).
- **Notifications:** webhook (JSON, Slack, Microsoft Teams Workflows, Discord, Telegram)
  and/or e-mail when a serial device is lost or comes back, a mapping fails to start,
  clients connect/disconnect, or a sign-in fails; repeat suppression, rate limit, test
  message (Settings → Notifications) (#31).
- **Dashboard:** search, state filter, sort, and start/stop/restart of selected mappings
  (`POST /api/mappings/bulk`); the table is only redrawn when it changed (the refresh
  answers 204 otherwise), so it no longer flickers or loses selections (#31).
- **Traces in the UI:** list and download a mapping's trace files (current + rotated);
  the console has a **hex view** with both directions and timestamps (a new read-only
  WebSocket); the text console's description now says what it shows (#31).
- **Modbus write from MQTT:** points with `"writable": true` take values from
  `<topic>/<point>/set` (coils FC5/FC15, holding registers FC6/FC16; the result goes to
  `.../set/result`); coils and discrete inputs (FC1/FC2) can be polled too (#31).
- **Sparkplug B:** a Modbus-polling mapping can publish as a Sparkplug B edge node whose
  devices are the Modbus units it polls (`unit1`, `unit2`, …): NBIRTH/NDEATH with `bdSeq`,
  DBIRTH/DDATA with `seq`, writes through DCMD, rebirth through NCMD; without a protobuf
  dependency (#31).
- **Import from the classic ser2net:** `ser2net.yaml` (4.x) and `ser2net.conf` (3.x) go
  through the import preview; options without an equivalent are listed as warnings. ser2net
  opens a device only while a client is connected, a mapping here keeps it open: of several
  ports on one device the first is imported enabled, the others disabled (#31).
- **Linux arm64 executable** (`ser2net-linux-arm64`, glibc ≥ 2.28: Raspberry Pi 3/4/5 with a
  64-bit OS, ARM gateways), tested like the x86_64 one in 9 clean distributions (#30).
- **Windows service** without extra software: `--install-service` / `--uninstall-service`
  (starts at boot, restarts after a failure, `--service-name` for several instances),
  through the Windows API (#30).
- **Docker image on GHCR** for amd64 + arm64 with every release (`ghcr.io/haliskilic/ser2net`),
  smoke-tested on both architectures (#30).
- Releases publish `SHA256SUMS`, a CycloneDX SBOM per executable and GitHub build provenance
  + SBOM attestations; the Windows exe is code-signed when a signing service is configured
  (SignPath or Azure Trusted Signing, `docs/SIGNING.md`) (#30).
- Automatic configuration backups: each change keeps the previous `config.json` in
  `data/backups/` (newest 50); admins can download or restore them in Settings, and a
  restore is itself backed up (#29).
- Import preview: the import shows what will be added / updated / removed first and then
  merges (same name = update, keeping the mapping's id, log and traces) or replaces all.
  A one-step POST without the preview step still replaces everything, as before (#29).
- Settings → Audit log: sign-ins and every change with user, IP, action and detail;
  search, filters, paging and CSV export. Records now carry the acting user (#29).
- `ser2net --healthcheck`, used by the Docker image's `HEALTHCHECK` (#29).
- `ser2net --about` prints the versions of Python, OpenSSL and the bundled components
  (for bug reports); `ser2net --licenses` prints the license texts of ser2net and every
  third-party component inside the executable. The releases also attach them as
  `*.THIRD-PARTY-LICENSES.txt` (#28).
- LGPL: the executables keep ldap3 as plain source files; `SER2NET_LIB_OVERRIDE=<dir>`
  loads a replacement version from that directory (#28).
- CI: mypy, pip-audit, coverage (the servers the tests start are measured too) and an
  offline-wheel check; Dependabot for pip and GitHub Actions (#28).
- `SECURITY.md`, `CONTRIBUTING.md`, this changelog, issue and pull request templates (#28).

### Changed
- Dependencies updated: starlette 1.10.0, uvicorn 0.54.0, websockets 17.4,
  python-multipart 0.0.33, anyio 4.16.0, click 8.5.0, idna 3.20, typing_extensions 4.16.0,
  markupsafe 3.0.4. Python 3.10 keeps starlette 1.7.0, websockets 16.1.1 and
  python-multipart 0.0.32, the last releases that support it. The offline wheels in
  `vendor/wheels/` are refreshed to match (#28).
- The optional packages bundled into the standalone executables and the Docker image are
  pinned in `requirements-optional.txt`; pyasn1 (ldap3) moves to 0.6.5, which fixes known
  vulnerabilities in 0.6.3 (#28).
- `app/web/routes.py` is split into one module per area under `app/web/routes/`; the
  REST API shares the mapping start/stop/delete code with the web UI (#28).

### Removed
- `INCELEME-RAPORU.md` (an outdated internal review) (#28).

## [2.7.1] — 2026-11-03
Long names stay inside the web panel; standalone executables need nothing else installed
(glibc ≥ 2.28 on Linux); in-process self-signed certificates (#26).

## [2.7.0] — 2026-11-03
TCP keepalive detects dead peers; connect timeout, max connection time and idle timeout
everywhere; optional web login (#24).

## [2.6.3] — 2026-06-12
RS-485 hardware auto-RTS in the mapping form.

## [2.6.2] — 2026-06-12
Review hardening: admin bind-IP validation, TLS data-bridge end-to-end test, doc fixes.

## [2.6.1] — 2026-06-12
Cluster: remote edit of a peer's mapping.

## [2.6.0] — 2026-06-11
Cluster: remote start/stop/restart, manual peers, per-node health.

## [2.5.0] — 2026-06-11
LAN cluster: auto-discovery and a unified fleet view.

## [2.4.0] — 2026-06-11
Standalone executables for Linux x64 and Windows x64 (PyInstaller), built and attached to
each release by a release workflow; `--version`; the Docker image includes the MQTT, LDAP and
OIDC packages.

## [2.3.0] — 2026-06-11
REST API (`/api/v1`, bearer token with admin/operator/viewer roles), Modbus RTU↔TCP gateway and
Modbus → MQTT polling, MQTT publishing, user roles (RBAC), LDAP/AD and OIDC sign-in, light/dark
theme, Dockerfile + docker-compose and CI; UDP allow-lists and RFC 2217 read-only are enforced.

## [2.2] — 2026-06-06
Python 3.10 support and a complete offline bundle (Windows and Linux).

## [2.1] — 2026-06-06
In-browser serial console.

## [2.0] — 2026-06-06
TCP client, UDP and serial↔serial transports, per-mapping TLS, traces, Prometheus metrics,
audit log, hotplug, export/import.

## [1.2] — 2026-06-06
Scale and performance (24 full-duplex bridges).

## [1.1] — 2026-06-06
Hardening and operations.

## [1.0] — 2026-06-06
First release: serial↔TCP (raw, telnet, RFC 2217), web UI, access control, logs.

[Unreleased]: https://github.com/haliskilic/ser2netweb/compare/v3.14.0...HEAD
[3.14.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.14.0
[3.13.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.13.0
[3.12.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.12.1
[3.12.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.12.0
[3.11.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.11.0
[3.10.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.10.0
[3.9.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.9.0
[3.8.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.8.0
[3.7.2]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.7.2
[3.7.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.7.1
[3.7.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.7.0
[3.6.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.6.1
[3.6.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.6.0
[3.5.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.5.0
[3.4.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.4.1
[3.4.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.4.0
[3.3.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.3.1
[3.3.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.3.0
[3.2.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.2.0
[3.1.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.1.1
[3.1.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.1.0
[3.0.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.0.1
[3.0.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v3.0.0
[2.9.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.9.0
[2.8.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.8.1
[2.8.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.8.0
[2.7.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.7.1
[2.7.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.7.0
[2.6.3]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.6.3
[2.6.2]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.6.2
[2.6.1]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.6.1
[2.6.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.6.0
[2.5.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.5.0
[2.4.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.4.0
[2.3.0]: https://github.com/haliskilic/ser2netweb/releases/tag/v2.3.0
[2.2]: https://github.com/haliskilic/ser2netweb/tree/v2.2
[2.1]: https://github.com/haliskilic/ser2netweb/tree/v2.1
[2.0]: https://github.com/haliskilic/ser2netweb/tree/v2.0
[1.2]: https://github.com/haliskilic/ser2netweb/tree/v1.2
[1.1]: https://github.com/haliskilic/ser2netweb/tree/v1.1
[1.0]: https://github.com/haliskilic/ser2netweb/tree/v1.0
