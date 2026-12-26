---
title: "Configuration and state files"
description: "What ser2netweb keeps in its data folder: config.json and its backups, logs, traces, traffic history and keys, their permissions and their secrets."
---

**🌐 [Türkçe](../tr/kilavuz/configuration.md) · [English](configuration.md)**

# Configuration & state files

All state lives in the **data dir** (default `data/`; `--data-dir`, or with `--config` the
config file's folder). The data directory is locked to owner-only (POSIX `0700`; Windows
`icacls` owner/SYSTEM/Administrators), so the files inside aren't readable by other users,
and on Linux/macOS the files the server creates are owner-only too. That applies to a folder
ser2netweb made or one holding only its own files (the ones below): a folder with other files
in it (`--config /etc/ser2netweb.json`, a home directory) keeps its permissions, only the
config file (and `backups/`, `logs/`, `traces/`) is made private, and the start-up log warns
when other accounts can use the folder — give ser2netweb a folder of its own:
- `config.json` — admin IP, password hashes, all mappings (atomic write), and the secrets
  ser2netweb has to use itself, in plain text (see *Secrets* below).
- `backups/` — the `config.json` every change writes, and the one it replaces when that
  isn't kept yet (newest 50, and besides them up to 10 an admin keeps under [Change
  history](change-history.md)): the newest backup is always the current `config.json`.
  Starting or stopping a mapping is a live change: it writes neither `config.json` nor a
  backup until it is saved as default. The begin and the end of a mapping's timed capture
  add no backup but update the newest one, so they don't push out the backups of real
  changes. A new backup's name sorts first also after the
  clock went back (it takes the newest backup's time with the next number; the list then
  also shows when it was really saved). The
  list shows which release wrote each one. Download or restore one under Settings →
  *Configuration backups*. A restore first shows what changes
  for sign-in and access, then brings back the mappings and settings; the user accounts
  and passwords, the REST API tokens (the accounts' own and the assistant tokens too, and whether
  they are switched on) and the cluster key stay as they are unless you tick the box to restore them
  too (that also signs everyone else out). The preview lists each assistant token that would come
  back or change, with its lines and rights, and those that would go (3.14.0). Whether assistants
  are paused or kept off a line stays as it is now, also with the box ticked, and an assistant token
  that is paused now stays paused. *Only its mappings*
  (and its CAN buses, and its mappings' bootloaders without their secret fields) goes
  through the import preview. A restore is applied like a reload of
  `config.json` (see below): mappings it leaves as they are keep running with their clients, its admin
  TLS is used at once (files that can't be loaded refuse the restore), its admin UI address
  at the next start. A restore can be undone too; a downloaded backup leaves out the
  session key. The list names each backup's accounts and marks the kept ones; an admin can
  delete one backup or all of them there (not a kept one: *Stop keeping* it in the change
  history first; *Delete all backups* leaves the kept ones). Deleting a user leaves the account (with its password
  hash) in the backups made before — a restore with accounts would bring it back — so
  *Remove it from the backups* takes an account that no longer exists out of every backup
  that has it (the rest of each backup stays as it was). All of it is audited. The
  backups are the versions of the [change history](change-history.md), which compares them and
  restores one mapping or CAN bus from one (operators too, without the secrets); a reload of
  `config.json` keeps the file it applied there as well. `backups/authors.json` notes who
  wrote each backup (the account, how, from where, when), for the change history; an entry
  goes with its backup (deleted, or pruned by *Retention*), *Remove it from the backups*
  takes an account's entries out too, and a release before 3.6.0 leaves the file as it is
  ([personal data](../PRIVACY.md)). `backups/kept.json` names the versions kept for good (the
  note, who kept them, when); a release before 3.9.0 leaves it as it is.
- `all.log` — global activity (size-rotated): also every REST API request but the
  successful polls of `/status`, `/health`, `/ports`, `/metrics` and `/openapi.json` and
  of the CAN buses (`/can/buses`, and of one bus the live state a script polls: `status`,
  `ids`, `frames`, `periodic`, `signals`, `jobs`, `captures` and the like), with the token's
  name, and the warnings and errors of the web server and other libraries (an
  address the admin UI can't use, a request it can't parse, the traceback of a request that
  failed; each message at most once a minute). On Windows, when another program holds it
  open and it can't be rotated, it is written on and rotated later, its older files kept.
  The Windows service also writes `service.log` (what Python itself reports, e.g. a crash;
  the previous start's kept as `service.log.1`) and, when it stops on an error, an entry in
  the Application event log; `audit.log` — sign-ins and failed ones, config changes, console / hex view
  opens, consoles that wrote to a device, trace downloads, mapping and audit exports and
  refused REST API tokens: who/from where/what (rotated). Searchable under Settings → *Audit
  log* (letter case and accents ignored, as on the dashboard), CSV export (UTF-8, commas, for
  scripts) and *CSV for Excel* (UTF-16 with tabs: opens in Excel by double-click with Turkish
  letters and columns intact, whatever the regional settings). Every `all.log` line is also
  written to stdout,
  which systemd's journal or Docker's container log keep under their own retention;
  `SER2NETWEB_LOG_STDOUT=off` keeps the lines in `all.log` only. `all.log` has a line with the
  client's IP address for every web UI page and change: Settings → *Audit log* → *Web UI
  requests in all.log* can log only changes and refused requests, or none (sign-ins and
  the audit records are logged either way).
- **Retention.** By default the logs keep their size limits however old the records are
  (all.log 10 MB × 6 files, audit.log 5 MB × 2, the newest 50 backups; a mapping log 15
  days). Logs hold IP addresses, user names and raw serial data, so a period can be set
  under Settings → *Retention* (admins): then all.log and audit.log begin a new file once
  their first record is a fifth of that many days old and delete a file once its first
  record is older — nothing older is kept, and at least four fifths of the period stay as
  far as the sizes allow (audit.log then keeps up to 6 files) — the mapping logs keep at
  most that many of their 15 days, and configuration backups named for an older time go,
  never the newest 5 nor the versions kept under [Change history](change-history.md). Checked at once when the period is saved (the mapping logs at the next
  hourly check) and then every hour; a clock set ahead while ser2netweb
  runs deletes nothing early (ages count from the clock at start-up plus the time it has
  run). Restoring a backup from before 2.9 resets the period to 0 (off). The copy of every
  log line on the standard output is kept by whatever collects it: Docker caps it with the
  `logging:` options of `docker-compose.yml` (or the `local` driver), systemd's journal with
  `MaxRetentionSec=` / `SystemMaxUse=` in `/etc/systemd/journald.conf`.
- `logs/<id>.log` — per-mapping log, its History panel's **Log** tab (hourly maintenance:
  lines older than 15 days are dropped, but never the last 1000 the Log tab shows, so a
  clock that jumps ahead or a
  corrected date doesn't empty it; with a shorter period set under Settings → *Retention*,
  nothing older than that stays, however few lines are left; a log over 100 MB is cut to
  90 MB).
- `traces/<id>-<name>` — a mapping's traffic trace. Traces are kept **only here** and
  rotate at their size limit (default 10 MB × 3 old files). Full paths from v2.7 configs
  are reduced to the file name, which is logged at start-up. A trace that can't be written
  (folder removed, disk full, no file handle left) pauses instead of stopping: the
  dashboard row and the Trace files tab say why, ser2netweb tries again every few seconds (making
  the folder again) and the trace then notes how many bytes are missing. A trace also
  pauses before the disk fills up: while the data folder's disk has less than 256 MB free
  (5% of a larger disk, at most 1 GB), checked at each new file and every 8 MB written; it
  goes on by itself once there is 10% more. Rotated files past a lowered *Rotated trace
  files kept* are deleted when the trace starts. Traces hold the raw traffic in both
  directions, personal data and passwords typed to a device included:
  delete them in History → Trace files once they are no longer needed (the file being written
  begins again with the next traffic), or have them deleted after a number of days without
  writes under Settings → *Retention* (off by default; checked every hour; the same panel
  shows the disk's free space and when traces are paused, `/metrics` has
  `ser2net_data_free_bytes`, and the *data disk almost full* notification can say so; a file a mapping
  keeps writing into begins anew once it holds traffic from that many days ago, so it goes
  too, that many days after its last write). Deleting a
  mapping deletes its traces; those of mappings a replace import or a restore removed stay until
  the next start (an undone restore finds them), which deletes them and logs how many.
- `can/<bus id>/`, `logs/can/<bus id>.log`, `traces/can/` — a CAN bus's own files, its log
  (trimmed like a mapping's; the bus page's **Log** tab shows its last 1000 lines) and its
  traces. They exist only once a CAN bus is set up; those
  of a bus that is gone are deleted at the next start, which logs it.
- `tls/` — certificate/key if self-signed is generated, and the TLS files uploaded in the
  browser (`uploaded-<hash>-cert.pem`, `-key.pem`, `-ca.pem`, set as the relative paths
  `tls/uploaded-…`). A relative TLS path (admin UI, a
  mapping or its MQTT connection: certificate, key, CA files; not the LDAP CA file) is a file
  in the data directory, e.g. `tls/cert.pem`,
  so it keeps working when the data directory moves. An absolute path that is no longer
  there after a move or a restore on another machine (native to Docker `/data`, another
  `--data-dir`, a backup from another host) and pointed into a `tls` folder is taken from
  this data directory's `tls/` (logged at start-up, and config.json is saved with the new
  path); backups and imports from before the move are handled the same way.
- `setup-code.txt` — the one-time code for first-run setup through a host name; it exists
  only until the first admin account does.
- `cert-notices.json` — which *TLS certificate about to expire* notifications were sent
  (per certificate file: its end date and the threshold), so a restart does not send them
  again. Deleted, they are sent once more.
- `update-state.json` — the update check's: when the next check is due, what the last one
  found, GitHub's ETag with the release's manifest and `SHA256SUMS`, the versions a *New
  ser2netweb release* notification went out for, the version that ran last, the versions
  whose installation failed, how the last installation ended, for the mode *Automatic*
  an admin's approval, the window its loop last ran in and its last attempt, and for the
  update rings the early-ring nodes' last answers and, per release, when it was found, first
  run well by an early-ring node and which ones failed it (*Update rings*). Written only
  while updates are on, or after an update from the command line (see [*Updates*](updates.md)). Deleted,
  the next check comes 15 to 45 minutes after the next start.
- `history/` — the traffic history of every mapping and CAN bus (3.6.0,
  [Traffic history](traffic-history.md)): a folder per line (`m-<mapping id>`, `c-<bus id>`) with
  its segments (`00000001.s2h`, ...) and `manifest.json`, kept up to the line's size; a gone
  line's until an admin deletes it; `notice.json` once an admin has read the dashboard's
  notice; `anchors.log`, each line's chain head every hour (a hash chain of its own, see
  *Hash chain*); `archive.json`, what each archive destination has of each line (its watermark,
  [Archive destinations](archives.md)), `archive-missed.json`, the records each
  destination missed (counted once), and `.archive-tmp/` while a file is made for one. Private to ser2netweb's account, as the rest of the data folder.
- `updates/` — a release that is installed by ser2netweb itself: `staged/<version>/` holds
  this installation's file of the release with its `update-manifest.json`, `SHA256SUMS`
  and `staged.json` (what was verified, and who approved a release that could not be); while
  an installation is under way also the small files its processes hand to each other
  (`request.json`, `pending.json`, `result.json`, `outcome.json`), and `update.lock`, which
  keeps two updates apart. One staged release is kept; it and the hand-over files go once
  the update has ended. Also here: `previous/`, the wheel of the version before a pip / pipx
  update ([the way back](updates.md)), `rollout.json`, the last rollout to the cluster,
  `relay/<version>/`, the files kept for the cluster's other nodes, and on Windows
  `update.log`, the service update's steps. Deleted while no update runs, a release is
  downloaded again when it is installed, but `previous/` is not made again before the next
  update: without it pip has no kept version to go back to.
- `jobs/` — the console's finished jobs (commands, sequences, file transfers): per job its
  status and result (`<ended>-<id>.json`) and its transcript (`<ended>-<id>.transcript.gz`),
  the last 500 jobs or 200 MB, the oldest deleted first; `running-<id>.json` while a job
  runs (a leftover one is listed as *interrupted* at the next start). Deleted by hand, the
  jobs are gone from the list.
- `transfers/` — a file uploaded for an XMODEM / YMODEM transfer from the console, until it
  has been sent (deleted then, and at every start).
- `bootenv/<mapping id>/` — the [Bootloader environment](bootloader.md)'s
  snapshots of a mapping's board (the last 100 per mapping; 3.6.0).
- `config.json`'s `console_library` (3.6.0) holds the console's saved commands and
  sequences: `shared`, `mappings` (by mapping id) and `users` (by account), each a list of
  items as the REST API shows them ([Console commands and sequences](console.md)).
- `config.json`'s keys for [assistant tokens](ai-lab.md) (3.14.0), each written only when it isn't
  at its default: `assistant_tokens` (of each its name, SHA-256, lines, rights, ends, account and
  which REST API token it was made with),
  `assistant_tokens_enabled` (`false`: none can be made or used), `assistant_token_idle_days` (30:
  those of an LDAP or SSO account rest after so many days without a sign-in; `0`: never),
  `assistants_paused` (`true`: all of them are paused) and `assistants_kept_off` (the lines closed
  to them, each with the time until which, in seconds since 1970; `0`: until somebody lets them on
  again): `{"m-<mapping id>": 1798300800, "c-<CAN bus id>": 0}`. A line entered there by hand
  without a usable time stays closed until somebody lets them on, and the log notes it.
  `personal_token_idle_days` (`0`: never) is the same number of days for the accounts' own access
  tokens. A line that is deleted leaves the assistant tokens; when it comes back from a backup or
  the change history, tick it again.
- `ha-discovery.json` (3.13.0) — what the mappings announced to Home Assistant, by broker and
  mapping, so that what is no longer wanted is taken back there. Deleted, a point removed
  meanwhile stays in Home Assistant.
- `sparkplug-bdseq.json` — the `bdSeq` of each Sparkplug B edge node's (group/node) last
  session; after a restart the numbering goes on from there. Deleted, the next start begins
  at 0.
- `sign-ins.json` (3.14.0) — when each account last signed in, so that it is still known once
  `audit.log` was rotated. Deleted, it is made again from what `audit.log` has. For a time that
  neither covers (an older release ran for more than a day and `audit.log` was rotated) no LDAP
  or SSO account counts as unused: the days without a sign-in are counted from the first record
  on. Times later than now, from a clock that ran ahead, are ignored.
- `hang.log` (and `hang.log.1`) — every thread's stack when the event loop watchdog ended
  ser2netweb (see [Run as a service](service.md)); `service.log` (and `.1`) — the Windows service's own
  log (above, with `all.log`).
- `ser2net.lock` — held while ser2netweb runs, so a second ser2netweb can't use the same data
  directory; `admin-requests/` — where `--set-password`, `--sign-out-all` and `--reload` hand
  their request to the running ser2netweb (see below).

**Secrets:** `config.json` holds, in plain text, the LDAP bind password, the OIDC client
secret, the SMTP password, the Microsoft 365 app's client secret, the webhook URL (which often carries a token), each mapping's
MQTT broker password and MQTT client key password, the CAN buses' (`can_buses[].mqtt`),
the TLS key passwords (a mapping's and
the admin UI's), the cluster
key (enough to read and change the mappings of every node) and the session key `secret_key`
(with the accounts in the same file, enough to make a valid sign-in), and the two-factor
sign-in key of each account that uses it, the credentials of the traffic history's archive
destinations (`history.archive`), the boards' autoboot stop strings, Linux passwords and reset
webhooks (`bootenv.boards.<id>.credentials`), and the REST API tokens of the remote nodes of
*Fleet updates* (`fleet.nodes[].token`: this node sends them). Local passwords are kept as
scrypt hashes and this node's own REST API tokens, assistant tokens too, only as hashes. `backups/`
holds earlier copies of the same file (a downloaded backup leaves out the session key), and the
mappings export holds the MQTT passwords and the MQTT and TLS key passwords. On this machine only
the account ser2netweb runs as can read them; treat every copy — a copied data folder or Docker
volume, a disk or VM image, a downloaded backup, an export — like a password vault.
[SECURITY.md](../../SECURITY.md) (*Stored secrets*) lists what to change after such a copy leaked.

**Personal data:** account names (an LDAP or SSO name is often an e-mail address), IP
addresses, sign-ins and failed sign-ins are recorded in `config.json`, `backups/`,
`all.log*` (and its stdout copy in the journal or Docker's log), `audit.log*` and `logs/`.
Notifications, LDAP, SSO, MQTT and the cluster send data off the host only when you set them
up, and there is no telemetry. **[docs/PRIVACY.md](../PRIVACY.md)** lists what is kept
where and for how long, who can see it, the settings that keep less, and how to answer an
access request or erase one person or the whole installation.

**Times** in `all.log`, stdout, `logs/<id>.log` and `audit.log` (also its viewer and CSV
export) are the server's local time with its offset from UTC: `2026-11-06 12:00:00+03:00`,
so the hour repeated when daylight saving time ends stays apart and a container's UTC lines
can't pass for local time. Lines written before 2.9 have no offset; the first 19 characters
are the same, so old and new lines in one file read alike (in older versions too). Lines in
trace files keep `YYYY-MM-DD HH:MM:SS` in the server's local time (the panels name its
zone), backups are named in UTC, and the live hex view shows the server's times in the
browser's time zone and says which. A log shipper that matches the old format with a regular expression needs
the optional offset (`[+-]HH:MM`) after the seconds. In Docker the zone is UTC unless `TZ`
is set ([`docs/DOCKER.md`](../DOCKER.md)).

Mapping ids (the `<id>` above, also used by the REST API) are 1–64 letters, digits or `_`,
and not a Windows device name (`con`, `nul`, `com1`, `lpt1` …); new mappings get 12 hex
digits. An id in any other form (hand-edited or imported) is
replaced when the config is loaded or the file is imported; the start-up log or the import
preview says so.

**Changing `config.json` while ser2netweb runs:** ser2netweb reads it at start-up and then works
from its copy in memory. After an edit by hand or by a tool (Ansible, a copied file), have it
read the file again — no restart: `systemctl reload ser2netweb` (an instance:
`systemctl reload ser2netweb@<name>`; all three units have `ExecReload`) or `kill -HUP <pid>`
(SIGHUP, Linux/macOS; `docker kill -s HUP ser2netweb`), `ser2netweb --reload` with the same
`--data-dir` (`/var/lib/ser2netweb` for the binary's unit, `/var/lib/ser2netweb/<name>` for an
instance; any platform, also for the Windows service and in a container) or Settings →
*Configuration backups* → *Reload config.json*. The file is checked as an edit is: when it
can't be read or doesn't validate (a value of the wrong type in a changed mapping, two
mappings on one port, no user accounts, a TLS pair that doesn't load, MQTT TLS files that
can't be used, an MQTT client ID, command topic or Sparkplug B node another enabled mapping
uses on the same broker) nothing changes and `all.log` says why. Other values are read as
at start-up: text in a number's place is converted, an unusable value takes its default,
with a load note in `all.log` (see REST API: *A value may be sent as text*). Otherwise it is applied part by part: a mapping whose settings didn't
change keeps running with its clients (one that should run but doesn't is started), a
changed one restarts, a removed one stops, a new one starts; the cluster restarts only when
its settings changed. The admin UI's certificate files and those of unchanged TLS mappings
are read again for new connections (a renewed certificate: e.g. certbot's
`--deploy-hook "systemctl reload ser2netweb"`; without a reload the old one stays in use,
which the daily certificate check logs and sends as *TLS certificate about to expire*). The admin UI's address takes effect only at the
next start (the log, the reply and Settings say so), as do `--data-dir` / `--config` and the
environment variables. In a terminal, SIGHUP from the terminal closing still ends ser2netweb
(cleanly). The log line and the audit record (`config_reload`) say what changed; the file
applied is kept in `backups/`, a version of the [change history](change-history.md). An edit that
isn't reloaded is noticed within seconds (a WARNING in `all.log`, a banner in Settings). A
change saved meanwhile — in the UI, a save as default, an LDAP/OIDC sign-in — is not refused,
but it writes the configuration in use: the edited file is kept in `backups/` first, and
`all.log`, the audit log (`config_outside_edit_replaced`) and Settings name that backup, with a
link to restore it. (An edited file the account ser2netweb runs as can't read, such as one put
there by root, is moved to `backups/outside-edit-<UTC time>.json`; `all.log` names it. It is no
backup of the list: put it back as `config.json`, readable by that account, and reload.) So
reload before saving anything else.

**Starting over:** stop ser2netweb, then delete the data directory (or everything in it; keep
`tls/` to reuse a generated certificate). Deleting only `config.json` resets the accounts,
settings and mappings, but `audit.log` (and its rotated copies), the rotated `all.log.1`–`.5` and
`backups/` stay (the logs and traces of mappings that no longer exist are deleted at the
next start), and whoever completes
the first-run setup next sees that audit log — the earlier users' names, addresses and
failed sign-ins — and those backups, with the earlier accounts and secrets, in Settings.
Don't do it while ser2netweb runs: its next save writes the configuration it has in memory,
accounts included, back to `config.json`. Copies outside the data directory stay too: the
journal (`journalctl -u ser2netweb`), Docker's container log (`docker compose down -v` removes
it with the `/data` volume, see [docs/DOCKER.md](../DOCKER.md)) and messages
notifications have sent. To get back in after a lost password, use `--set-password`
instead (see [Security](security.md)): it keeps everything else. `admin-requests/` only holds a
command-line request until the running instance takes it.

**Going back to an older version:** stop the service and copy the data folder first. A
release drops the settings it doesn't know at its first save — 2.7.x at once in Docker (with
`SER2NETWEB_BIND_IP` it saves at every start) — and 2.7.x keeps no backups; it also refuses
Modbus coil / discrete-input points (fn 1/2), so a config with them doesn't start there.
Since 2.9.0 the newest backup is always the current `config.json`, so the newer file is still
in `backups/` after an older release replaced it: after upgrading again, restore it under
Settings → *Configuration backups*. A `config.json` written by a newer release (its
`written_by`), or with settings this release doesn't know, is reported at start-up and on
that page. From 3.5 to 3.4 or older: the update ring's settings (`updates.ring`,
`ring_wait_days`), the remote nodes of *Fleet updates* (`fleet`) and the tokens with a
scope (`scoped_api_tokens`) are reported as unknown and left out at the first save, so
those tokens stop working there. From 3.6 to 3.5 or older: the console's saved commands and
sequences (`console_library`) are reported as unknown and left out at the first save (the
backup keeps them). From 3.8 to 3.7: the mappings' bootloader settings (`bootenv.boards`)
are left out at the first save, and 3.7 runs from the profiles' own as before — what was
changed in 3.8 is not there (*Upgrading to 3.8.0* in [Bootloader
environment](bootloader.md)). From 3.9 to 3.8 or older: the marks of the versions
kept under Change history (`backups/kept.json`) are ignored, so the older release prunes a
kept version like any other (beyond the newest 50, by *Retention*) and *Delete all backups*
deletes it; copy the ones you need out of `backups/` first. The file stays as it is: back
on 3.9 the marks of the versions still there apply again. From 3.13 to 3.12 or older: a
mapping's earlier console output, BREAK length and line actions (`options.console_replay_kb`,
`break_ms`, `line_actions`) are left out at the first save (the console opens empty, a BREAK lasts
0.25 s); a saved sequence with a DTR / RTS step or a BREAK of its own length stays in the library
but can't be run there. From 3.14 to 3.13 or older: the assistant tokens and the settings around
them (`assistant_tokens` and the keys beside it, above) are reported as unknown and left out at the
first save, so those tokens stop working there; the backup keeps them. With this release's systemd
units, a release before 2.9.0 ends on `systemctl reload` (it took SIGHUP as stop) and systemd leaves
it stopped: put the older release's unit back, and remove the `notify.conf` drop-in, which such a
release never answers.

**Copying an installation** (a disk or VM image, a copied data folder or Docker volume):
`config.json` holds the node's identity — its cluster id (`instance_id`) and the key that
signs sign-ins (`secret_key`). Copies would hide each other in the cluster, and a sign-in to
one would be valid on the other. Delete both entries from `config.json` before taking the
image (new ones are made at the next start). Copies that already run are reported in the log,
the fleet view and Settings → LAN cluster; there, *Give this node a new identity* gives one of
them a new id and session key (everyone signed in to it is signed out).

**Session lifetime:** Settings → *Web UI access* → *Session lifetime* (default 8 hours).
When a session ends, the dashboard says so instead of going on showing old states (it
doesn't reload, so an open form keeps its changes; with unsaved changes the link signs in
in a new tab), and signing in again leads back to the page you were on. What an action did,
or why it failed (with the server's reason), appears at the bottom of the window; a panel
whose refreshes fail, or get no answer for 20 seconds, is marked *not up to date*, and so is
a line's History tab. The mapping form asks before unsaved
changes are thrown away. In the console, **Shift+Tab** moves the keyboard focus out (Tab
goes to the device).
**Import:** shows a preview first; choose *merge* (update mappings with the same name, add
the new ones) or *Replace*. Settings an export of an older version doesn't have (2.7's
Modbus points have no `writable`, no trace rotation, no Sparkplug B, ...) are named in the
preview; a merge keeps their current values, *Replace* gives them the defaults. A mapping's
content alerts are kept in the same way: an export names them only when there are any, so to
remove them with a merge write `"content_rules": []` in the file. A password the file has only
as `********` (an answer of the REST API) keeps the stored one. The
one-step import of 2.7 scripts (a POST without `step=preview`) still replaces all mappings
from a JSON file; a classic ser2net file is taken only through the preview.
**Export** writes the mappings as a UTF-8 JSON file (non-ASCII names and topics as they are,
like `config.json`); the import reads it (and the escaped files of older versions). An
admin's export also holds the CAN buses, with their MQTT passwords; an operator's leaves
them out, as an operator's import does.
**Bootloaders travel with their mappings** (3.9.0): the export also holds each exported
mapping's bootloader settings (mapping → **More** → **Edit** → **Bootloader**) and default environment,
and the profiles those name, under a `bootenv` key shaped as `config.json`'s (`boards`,
`mappings`, `profiles`; a profile with only what an apply writes — its variables,
parameters, write method, RAM address, protected and volatile variables, saveenv, the
reboot check). It never holds the bootloader's secret fields — the autoboot stop string, the
Linux login password, the reset webhooks' URLs and header line: a board's `credentials` say
`********` for one that was set, nothing more. A node without any bootloader exports what
3.8 did. An admin's import — of such an export, of a `config.json`, or a backup's *Only its
mappings* — brings them by the id the import gives each mapping (a merge by name keeps the
existing id). A file that **speaks about bootloaders** — an export with a `bootenv` part, a
`config.json` or backup written by 3.8.0 or later — is taken as it is: each of its mappings
gets the board and default environment the file has for it, and *none* where it has none,
as *Restore as it was* in the [change history](change-history.md) does. A file that **says
nothing about them** — an export of an older release, or of mappings without a bootloader
— leaves each mapping's own; a `config.json` written before 3.8.0 brings the boards the
upgrade to 3.8.0 makes of it (for a mapping it makes none for, the mapping's own stays). A
backup of this node written before 3.8.0 (*Only its mappings*, and a whole restore) is read
as the change history reads it: the boards its upgrade made then, by that upgrade's own
save — not by what the data folder holds now — and *none* for the others; when that save
can't be read now, the restore is refused (try again). The preview's rows say which
applies. **Secret fields never come from a file:** a mapping
updated in place keeps its own, a new one has none — the preview names those to fill in,
and a webhook reset without its URLs becomes *none*, as a Copy's does. A part of the file
that can't be used here (a board with a field of another version, a default environment
that doesn't fit the profile it then names — a value that is no parameter of it, the other
bootloader type of the board the mapping ends up with — or whose profile is in neither) is
left out with why, and that part of the mapping stays as it is; the rest comes. A profile
the file brings is added when no profile has its name and an imported default environment
names it (up to the 200 profiles that can be kept); one of that name stays as it is, also
when its content differs (the row says so), and the default environments name it. They
are saved at once, in the import's own save (they are no live settings); an operator's
import leaves them as they are, and its preview says so. The preview shows each mapping's
bootloader after the import (its type and default environment's profile) and, for one it
updates, what changes — a mapping that is the same but for its bootloader counts as
updated; a board regular expression this version refuses makes the preview (and a REST dry
run) say the import can't be applied. Releases before 3.9.0 import such a file as well:
they ignore its `bootenv` key and take its mappings and CAN buses as before.

---

**Next:** [License](license.md) · **Related:** [Command-line options and environment variables](command-line.md) · [Change history](change-history.md) · [Personal data](../PRIVACY.md)
