**🌐 [Türkçe](tr/PRIVACY.md) · [English](PRIVACY.md)**

# Personal data in ser2netweb

This page lists what ser2netweb stores and sends that can identify a person, how long it is
kept, who can read it, and the settings that change it. It states facts about the software;
whether a deployment meets a law (KVKK, GDPR or another) depends on how it is used and is for
the organisation running it to decide. Nothing here is legal advice.

## What is stored, and for how long

Everything ser2netweb writes is in its data directory (default `data/`; Docker: `/data`;
systemd: `/opt/ser2netweb/data` for a source checkout, `/var/lib/ser2netweb` for the binary
and the `.deb` / `.rpm` / AUR package, `/var/lib/ser2netweb/<name>` for an instance; Homebrew:
`$(brew --prefix)/var/ser2netweb`; the snap: `/var/snap/ser2netweb/common/data`; Windows
service: `C:\ProgramData\ser2netweb`, a named one `C:\ProgramData\ser2netweb\<name>`; the
same with `ser2net` up to 2.9.x; a pip / pipx install: the user's data folder,
`~/.local/share/ser2netweb`, `~/Library/Application Support/ser2netweb` or
`%LOCALAPPDATA%\ser2netweb`), but for an entry in the Windows Application event log when the
service stops on an error. The directory is readable only by the account
ser2netweb runs as (POSIX `0700`, files `0600`; Windows: owner, SYSTEM and Administrators). Nothing in
it is encrypted: use full-disk encryption where the host needs it.

| Where | Personal data in it | Kept | Who can see it |
|---|---|---|---|
| `config.json` | the accounts: user names (an LDAP or SSO name is often an e-mail address or a UPN), roles, local password hashes (scrypt), an SSO account's identifier at the identity provider (`sub`), the two-factor sign-in key of an account that uses it; the LDAP bind DN; the SMTP user name, the sender address, the notification e-mail recipients and Telegram chat id; the names of the REST API tokens and assistant tokens, with the account they belong to; the client address lists of mappings; the remote nodes of *Fleet updates* (their names, addresses and the REST API tokens this node uses there, in plain text); each account's own saved console commands and sequences (`console_library`), under its name | until changed; an account's own commands go when it is deleted | admins in Settings (no hashes, secrets masked); operators see the mappings and can export them |
| `backups/` | the `config.json` each change wrote and earlier copies, so also the accounts that were deleted since | the newest 50 (by count: on a busy node hours, on a quiet one for good); with a period under Settings → *Retention*, older ones are deleted, but never the newest 5; besides them up to 10 versions an admin keeps under *Change history*, until they are released | admins: Settings → *Configuration backups* (list with each backup's accounts, download, restore, delete); in *Change history* (passwords, keys and tokens masked): viewers and up the mappings', CAN buses' and port pools' differences (the web page shows viewers which settings differ, not their values; a viewer REST token gets the values, as its `GET` of a mapping does), admins the other settings sections |
| `backups/authors.json` | who wrote each backup: the account name (a REST API token's name, a cluster node's `cluster-peer:NODE/USER`), how (web UI, REST API, cluster, command line, …), the client IP address, the request (method and path) and the time | as long as its backup: an entry goes when its backup is deleted or pruned by *Retention* | operators and up: account, way and time in *Change history*; admins also the IP address and the request |
| `backups/kept.json` | the versions an admin keeps: the note (free text), who kept it (the account name, or a REST API token's name) and when | until the version is released (an entry of a backup that is gone goes at the next change of the file) | everyone who sees *Change history*: the note; operators and up also who and when |
| `all.log`, `all.log.1`–`.5` | sign-ins (account name, role, IP address), failed sign-ins (the account name, or `(unknown user)` for a name that is no account, and the IP address), one line per web UI request (IP address, method, path, status) and per REST API request but the monitoring polls (the same, and the token's name), client connects and disconnects (IP address and port; a TLS client certificate's subject), a copy of each audit record, LDAP / SSO refusals (the name) | rotated at 10 MB, 5 old files kept (about 60 MB): how long that is depends on the traffic; with a period under Settings → *Retention* (off by default), no record older than that many days | the account ser2netweb runs as (not shown in the UI) |
| `audit.log`, `audit.log.1` | time, client IP address, account, action and detail of sign-ins, sign-outs and failed sign-ins (also SSO sign-ins that failed and wrong two-factor codes), failed password changes, refused cluster requests, directory accounts removed for not signing in, configuration changes (a LAN cluster node's change as `cluster-peer:NODE/USER`) (through the REST API: the token's name as the account), console / hex view opens, console sessions that wrote to a device (how many bytes), trace and backup downloads, trace deletions, configuration and audit log exports, REST API requests refused for their token; what assistant tokens did (3.14.0; past 60 records a minute of one token: how often it did what on which line) | rotated at 5 MB, 1 old file kept; with a period under Settings → *Retention*, up to 5 old files and no record older than that many days | admins: Settings → *Audit log* (search, filter by user, CSV) |
| `sign-ins.json` (since 3.14.0) | when each account last signed in (its name and the time), and from when to when sign-ins were recorded. It decides when an unused LDAP or SSO account's tokens rest and when the account is removed (Settings → *Users*), also after `audit.log` was rotated | as long as the account | the account ser2netweb runs as (admins see the time in Settings → *Users*) |
| `logs/<id>.log` | a mapping's events: client connects and disconnects (IP address and port; a TLS client certificate's subject), errors | 15 days or 100 MB, trimmed hourly (the last 1000 lines stay, a file over the size is cut to 90 MB); with a shorter period under Settings → *Retention*, no line older than that; deleted with the mapping | viewers and up (the mapping's History → Log tab) |
| `logs/can/<bus id>.log` | a CAN bus's events: starts and stops, its services' clients connecting and leaving (IP address and port), lending (the account and address it was lent to), errors | trimmed as a mapping's log; those of a bus that is gone are deleted at the next start | viewers and up (the bus page's Log tab, since 3.8.0) |
| `traces/<id>-<name>` | with a mapping's trace on (off by default), or during a timed recording an operator starts in its History → Trace files tab (`traces/<id>-capture.log`): the traffic itself, whatever the device and its clients send — also what is typed at a device's prompt | 10 MB × 3 old files by default (`trace_max_mb`, `trace_keep`); with a period under Settings → *Retention* (off by default), deleted that many days after their last write; deleted with the mapping, or by an operator in its History → Trace files tab; those of a mapping an import or a restore removed until the next start | operators and up (list, download and delete, audited) |
| `history/<line>/` | the traffic history of every mapping and CAN bus (on by default, since 3.6.0): each session's client address and port, account or token name, role, TLS client certificate's subject, when it began and ended; the line's events with who caused them; and the traffic itself, as it was — what the device sent and what its clients sent to it, also passwords typed at a device's prompt (nothing is redacted), CAN frames | up to its size per line (100 MB by default; Settings → *Traffic history*): the oldest records go first; a deleted mapping's or bus's until an admin deletes it | viewers and up: sessions (with addresses and user names) and line events; operators and up: the traffic (view, search and download, every download audited); admins delete |
| `jobs/` | the console's finished jobs (commands, sequences, file transfers, a board's bootloader jobs; since 3.6.0): who started each (account or token name, role, IP address), when, on which mapping, with which parameter values, its result, and a transcript of what was sent to the device and what it answered, also passwords a command or a sequence sent (not masked; a bootloader job shows the board's stop string and Linux password as `******`) | the last 500 jobs or 200 MB, the oldest go first, however old they are: *Retention* does not apply, and deleting the account or the mapping leaves them | operators and up: the console's *Jobs* (every job, with its transcript) and the REST API |
| `bootenv/<mapping id>/` | the bootloader environments read from a mapping's board: who had each read (account or token name) and when, the board's serial number and MAC address, its variables as they were | the last 100 per mapping, *Retention* does not apply; a mapping's go at the first start after it was deleted | operators and up: the console's bootloader pane → *Snapshots*; admins delete them there |
| in memory only | sign-in attempt counters (IP address, name), ended sessions, when each REST API token was last used, the last two-factor code accepted and the wrong codes per account; what assistant tokens (AI assistants, test rigs) ask to do, the reasons they reserve lines for and their last 200 actions and last 100 refused ones with the bytes, with the token's name, its account and who answered | until their time window ends or ser2netweb stops | operators and up: the page *Assistants* and the REST API (assistant tokens' part) |

Failed sign-ins, REST API requests refused for their token, console / hex view opens and
console sessions that wrote to a device are recorded one by one only up to a limit (20
failed sign-ins in 10 minutes), then summed up in one record. Up to 2.8.0, a failed sign-in
recorded the user name exactly as it was typed (which can be a password typed into the
wrong field); 2.8.1 records `(unknown user)` instead, but older records are not rewritten —
see *Erasing* below.

**Copies outside the data directory.** Every `all.log` line is also written to stdout:
under systemd the journal keeps it (`journalctl -u ser2netweb`, readable by root and the
`systemd-journal` and `adm` groups, under the journal's own retention), under Docker the
container log (until the container is removed; cap it with `logging:` in compose). A
Windows service writes nothing to stdout.

**The browser** keeps cookies: the session (signed, not encrypted: it holds the account
name; as long as a sign-in lasts — 8 hours by default, Settings → *Web UI access*), the CSRF
token (as long), the language (1 year), during an SSO sign-in its state (10 minutes) and,
between the password and the code of a two-factor sign-in, the account name (5 minutes).
`localStorage` holds the theme and the dashboard's filter. No other site's cookies or
scripts are used.

**Shown in the UI:** the dashboard lists each connected client's IP address and port to
every role, also to open-access visitors without an account, and so does the REST API's
status (with the token). Behind a reverse proxy the address recorded everywhere is the
proxy's, unless it is listed under Settings → *Reverse proxy* → *Trusted proxies*.

## What leaves the host

Only what you set up, and the update check; nothing else is on by default but the web UI
itself.

- **Update check** (Settings → *Updates*, on by default since 3.3.0): 15 to 45 minutes
  after a start, then once every 24 hours (*Check every*, plus up to an hour at random),
  one HTTPS request to GitHub's API (`api.github.com`) for ser2netweb's latest release. It
  carries `User-Agent: ser2netweb`, the ETag of the previous answer (`If-None-Match`) and
  GitHub's API headers, nothing else: no version, no instance id, no host name, nothing of
  the configuration or the use. Only when that release is newer than this one: its
  `update-manifest.json` and `SHA256SUMS` from `github.com` (served from GitHub's file
  storage) and one more API request for the manifest's attestation, the same for every
  installation, so nothing says which kind of installation asks. A folder or web server
  set as the source (Settings → *Updates* → *Sources*) is read instead, and compared with
  GitHub's manifest of the same release (one request to `github.com`) unless *Compare a
  folder's or web server's files with GitHub's release* is unticked. GitHub (and a proxy in
  between, `HTTPS_PROXY`) sees this server's IP address and the time, as for any visit;
  GitHub's privacy statement applies. The check downloads and installs nothing. To switch
  it off:
  Settings → *Updates* → *Mode*: *Off: don’t check*, or `"updates": {"mode": "off"}` in
  `config.json` (then `ser2netweb --reload`); off, nothing at all is sent.
  `ser2netweb --check-update` checks once when you run it, also while it is off. The
  optional *New ser2netweb release* notification goes out like any other (below).
- **Installing an update** (when an admin clicks *Install*, calls
  `POST /api/v1/updates/install` or runs `ser2netweb --update`; with *Mode*: *Download* or
  *Automatic* the download alone already when a release is found, and *Automatic* installs a
  patch release, or one an admin approved, by itself in the maintenance window): this installation's file of the release
  is fetched from `github.com`, and GitHub's API is asked for the attestation of that file.
  Both requests name the file, so GitHub then also sees which kind of installation asks (the
  Windows exe, the Linux binary for its CPU, the Python wheel); still no version, no id and
  nothing of the configuration, and the same `User-Agent: ser2netweb`. The sources are asked
  as in a check, and the installer of the Linux service asks GitHub once more for what it
  verifies itself. A folder as the source sends nothing; a web server as the source sees the
  request for the file. A pip installation is updated by pip, whose requests are pip's own:
  to the package index it is configured with (PyPI by default), with pip's User-Agent, which
  names the Python version and the system. Who asked for an installation, and who approved
  a release that could not be verified, is in the audit log; the approval is also in
  `updates/staged/` in the data folder until the update has ended.
- **Updates through the LAN cluster** (only with the LAN cluster on): a node whose *Mode*
  is *Download* or *Automatic* relays the release it verified to the other nodes. It downloads, as for
  itself, the files the other nodes' installations take and asks GitHub for their
  attestations, so GitHub then also sees which kinds of installation are behind this
  address; it keeps them in `updates/relay/` in the data folder (only the newest release).
  A node with another node as its source (`peer <node>`) asks that node instead of GitHub,
  on the LAN only and signed with the cluster key: for the release's manifest,
  `SHA256SUMS` and its own installation's file; the relaying node logs which file it sent to
  which address. Every node's answer to the other nodes (with the key) now also says which
  file of a release its installation takes and the kind of its installer. Nothing of this
  goes beyond the LAN but the relaying node's requests to GitHub. A fleet rollout (an
  admin's *Update nodes…*) sends each node it asks, signed with the cluster key, the
  version, the rollout's id and the admin's account and node name, which that node's audit
  log keeps; the coordinating node keeps the nodes' names, addresses, versions and states in
  `updates/rollout.json` until the next rollout. Every node's answer to the other nodes
  also says whether its installer restarts it, how its last installation ended and whether
  it takes such a request, and since 3.5.0 its update ring (early or main) and the versions
  whose installation failed there (not why); a main-ring node keeps the early-ring nodes'
  names, versions, last installations, failed versions and when it last heard from them in
  `update-state.json` (a node not heard from for a week while a release is offered is
  dropped).

- **Notifications** (Settings → *Notifications*, off by default): to the webhook (Slack,
  Microsoft Teams, Discord, Telegram, any JSON service) and/or by e-mail. Every message
  names the host, the instance and the mapping. *Client connected / disconnected* add the
  client's IP address and port; *Failed sign-in to this UI* adds the account name (or
  `(unknown user)`) and the IP address; *Serial device lost* and *Mapping failed to start*
  the error; *Traffic content matched* (a mapping's content rules, none by default) an
  excerpt of the traffic around the match, as it is. *Leave out personal data* sends
  addresses only as their network (`10.0.5.x`, IPv6 /48), no account names and no traffic
  excerpts; *Send each recipient a message of their own* keeps the
  e-mail recipients from seeing each other. With *Microsoft 365 without a password* the app's
  tenant ID, client ID and secret go to `login.microsoftonline.com` for an access token, and the
  message to `smtp.office365.com`. Where the data goes (and whether abroad) is up
  to the service you choose.
- **Syslog (RFC 5424)** (Settings → *Syslog (RFC 5424)*, off by default): streams the chosen
  streams (*audit* records, *alerts*, and/or *system* `all.log` lines) over UDP, TCP or TLS
  to the collector you configure. Every message carries the host/instance name and structured
  data for the stream. *Leave out personal data in Syslog messages* masks IP addresses to
  their network (`10.0.5.x`, IPv6 /48) and omits account names and traffic excerpts. Over UDP
  or plain TCP, records cross the network unencrypted; use TLS (with certificate verification
  on by default) across untrusted networks.
- **LDAP sign-in:** the user name and password go to the directory server you set; its
  groups are read to choose the role. Only the name and the role are kept.
- **SSO (OIDC) sign-in:** the browser goes to the identity provider; ser2netweb keeps only the
  user name (the claim you set), the role and the provider's identifier of the person (`sub`).
- **MQTT / Sparkplug** (per mapping, off by default): the device's data goes to the broker.
- **LAN cluster** (off by default): signed UDP beacons on the local network (instance id,
  its name — the host name unless one is set —, web UI address, up to 32 of the host's IPv4
  addresses, a boot id and the time); nodes with the key see each other's mappings and client
  counts, not client addresses, and the audit log of a node a peer changed names the peer and
  its user (`cluster-peer:NODE/USER`).
- **Fleet updates** (only for the remote nodes an admin added there, and only while an
  admin has the page open or acts on it): requests to those nodes' REST API, to the address
  entered, with the token kept for each (`Authorization: Bearer`) — over HTTPS to the
  certificate confirmed, over plain HTTP only for a node marked *I trust this network*,
  where the token is readable on the way. They ask what the node runs and what its update
  check found, and do what the admin clicked (check, approve, install); the node's audit log
  records them under the token's name. *Create it on the node* sends the user name,
  password and two-factor code an admin types to that node once, to have a token made; they
  are not kept or logged here. The tokens are kept in `config.json` (in plain text: they are
  sent) and in `backups/`, until the node is removed.
- **Subnet scan** (Fleet updates → *Scan the network…*, only when an admin starts it): one
  `GET /api/v1/health` request — no token, no password, `User-Agent: ser2netweb` — to every
  address of the range entered (at most 256, of a private, link-local or loopback network)
  on up to four ports, over HTTPS and HTTP. Whatever answers there sees this node's address;
  the list of what answered as ser2netweb stays in memory until the next scan; the audit log
  records who scanned which range (`fleet_scan`).
- **Traffic history** (on by default since 3.6.0): nothing of it leaves the host by itself.
  It leaves when someone downloads it (the History tab, `GET /api/v1/history/.../export`;
  every download is in the audit log with who, the line, the range and the format) or reads
  it through the REST API, also with a token of the scope *History: read* (a collector); the
  notifications *history_paused*, *history_gap* and *history_broken* name the line and the
  reason, no traffic. A download holds what the line held: client addresses, user names and
  the traffic itself, passwords typed to a device included. Another node of the LAN cluster,
  and a node that added this one to its *Fleet updates* with a token that has the scope
  *History: read* here (only that: a token without scopes reads none of it, whatever its
  role), read it too, for its signed-in users (3.6.0: its All history page, a line's History
  tab there): the cluster request names that node's user and role, this node applies its
  rules to them and records a download as `cluster-peer:<node>/<user>`; the fleet request
  names that node's user (`X-Ser2net-Acting-User`), recorded with a download as its claim; a
  cluster node's session search sees the sessions' addresses and user names. Between cluster
  nodes that serve plain HTTP it crosses the network in clear.
- **Archive destinations of the traffic history** (Settings → *Traffic history* → *Archive
  destinations*, none by default; admins only): each destination an admin adds receives the
  history of its lines, file after file, and keeps it as long as it keeps files (ser2netweb
  never deletes anything there): what a download would hold — client addresses, user names,
  the traffic itself, passwords typed to a device included — in the format chosen, with a
  `.sha256` file that names the line, the node and the line's chain head. It goes to a
  folder of this computer (a mounted network share sends it on), to an SFTP server (host key
  confirmed by an admin), an FTPS or HTTPS (WebDAV, S3-compatible) server (certificate
  checked), an SMB share (encrypted), or — only with *I trust this network* — plain FTP,
  unencrypted SMB or `http://`, where anyone on the way can read it. With *The configuration
  backups too* a destination also receives `config.json` each time it changes (without the
  session key, as a downloaded backup): the accounts' password hashes, the API tokens'
  hashes, the other secrets in it (the destinations' credentials too), **only encrypted** to a
  key pair the admin's backup passphrase gives (X25519, AES-256-GCM; only its public key is
  kept on the node, so nothing there — nor in a copy of the data folder or a downloaded
  backup — decrypts a backup, only the passphrase does; each backup is also sealed with a
  second key the passphrase gives, so a destination can't forge one). Where the data then is
  (and whether
  abroad) is up to the destination you choose. Every change of a destination is in the
  audit log; the notifications *archive_failing* and *archive_behind* name the destination
  and the line, no traffic.
- **AI assistants** (Settings → *AI assistants (MCP)*, off by default, since 3.13.0): ser2netweb
  sends nothing by itself, but an assistant with a REST API token reads the lines' names and
  status and, with an operator token or the scope *History: read*, the recorded traffic, and passes
  it on to the company that runs its model, perhaps abroad. Users and client addresses of the
  sessions aren't in its answers; the traffic can hold personal data and passwords. With an
  assistant token (3.14.0) it reads the lines the token names only, and may work on them; when a
  person works on such a line, the assistant is told that person's account name. `all.log` names the
  token, the tool and the line of each call, the audit log what an assistant token did (how many
  bytes it sent, the first CAN frames, Modbus values and the values given to a saved sequence as
  they were) and who approved it or took over
  ([AI assistants](user-guide/ai-assistants.md), [in a lab](user-guide/ai-lab.md)).
- **No telemetry.** ser2netweb makes no connection of its own beyond the ones above: no usage
  statistics, no crash reports, and the update check says nothing about this installation.
  The web UI loads only its own files (no fonts, CDNs or analytics; its
  Content-Security-Policy allows nothing else).

## Settings that keep less

| Setting | Effect | Default |
|---|---|---|
| Settings → *Audit log* → *Web UI requests in all.log* | only changes and refused requests, or none | every page and change |
| `SER2NETWEB_LOG_STDOUT=off` (systemd: a commented line in `ser2netweb.service` and `ser2netweb@.service`; add it to `ser2netweb-standalone.service` with `systemctl edit`) | the log lines only in `all.log`, no journal / Docker copy | on |
| Settings → *Notifications* → *Leave out personal data* | addresses as their network, no account names, no traffic excerpts | off |
| Settings → *Notifications* → *Send each recipient a message of their own* | one e-mail per recipient | off |
| Settings → *Syslog (RFC 5424)* → *Leave out personal data in Syslog messages* | IP addresses as their network, no account names, no traffic excerpts | off |
| Settings → *Retention* | no log record, backup or trace older than that many days | off |
| Settings → *Traffic history* → a line's size, or *off* (also on its History tab; admins) | a smaller history, or none, of that line's sessions and traffic (what it has stays until deleted there). These settings are in `config.json`'s `history` section, which 3.5 and older drop at their first save: once 3.5 or older has saved a change and the node is upgraded again, every line records again with the default size, a line an admin had turned off too, until it is turned off again | 100 MB per line, on |
| Settings → *Users* → *Remove LDAP / OIDC accounts not signed in for (days)* | unused directory accounts removed (never an admin, a local account or the last accounts) | off |
| Settings → *Web UI access* → *Sign-in notice* | a notice (e.g. a privacy notice) on the sign-in page, with a link | none |
| Settings → *Updates* → *Mode*: *Off: don’t check* | no update check: nothing is sent to GitHub | on (*Notify*: once a day) |
| Settings → *Updates* → *Compare a folder’s or web server’s files with GitHub’s release* unticked | with a folder or web server as the source, nothing is sent to GitHub | ticked |

## Access requests

To show someone what is recorded about them: Settings → *Audit log*, filter by their
account (and search for their IP address), then *CSV*. On the host, search `all.log*` and
`logs/*.log` for the name and the address, and the journal (`journalctl -u ser2netweb | grep …`)
or `docker logs`. The rest is per line and per board:
- traffic history: *All history* → *Search the sessions* finds a person's sessions by account
  or address; a session's traffic is on its line's History tab, to view and download;
- console jobs: `GET /api/v1/console/jobs` (an operator token) names each job's account and
  address (`by`, `ip`), as the files `jobs/*.json` on the host do; a job's *Transcript* is in
  the console's *Jobs*;
- bootloader environments: the files in `bootenv/` name who had them read (`by`).

## Erasing

**One person:**
1. Settings → *Users* → *Delete*. An LDAP / SSO account comes back at the next sign-in while
   the directory still gives it a role: remove it there too.
2. Settings → *Configuration backups* → *Remove it from the backups* (the backups made
   before the deletion still hold the account, its password hash and the console commands it
   saved for itself: all of them go). This also takes the
   account's entries out of `backups/authors.json`, which names who wrote each backup: as
   itself, with its access tokens or through another cluster node (`cluster-peer:NODE/NAME`),
   in any letter case; and its name out of the requests the other entries keep. Those
   versions then show the audit records near their time instead (step 3). It also takes
   the name out of `backups/kept.json` where the account kept a version (the version stays
   kept; a note is kept as written: edit it, or release the version, to remove it); a name
   that only `kept.json` still holds is offered there too. A name that was
   never an account in a backup (such as a user on another cluster node) is not offered
   there: *Delete all backups* removes authors.json with them (but for the versions kept
   under *Change history*: release them first). The account's own saved console commands stay
   in the backups from before the deletion, under its name, until those are deleted.
3. Logs: ser2netweb doesn't edit its logs; the records go as they rotate (above). To remove them
   sooner, stop ser2netweb and delete or edit `audit.log*` and `all.log*` (that also removes the
   records of everyone else in them: decide by your own rules), and the journal
   (`journalctl --rotate` then `journalctl --vacuum-time=…`) or re-create the container.
4. Traffic history: it is not edited record by record either; its records go as each line's
   size is reached. To remove them sooner, an admin deletes the history of the lines the person
   used (Settings → *Traffic history*, or the line's History tab → *Delete this history*: a
   line that records goes on with an empty one; audited), which removes everyone else's
   records on those lines too.
5. Console jobs and bootloader environments: they go only by number and size (above). To remove
   them sooner, stop ser2netweb and delete the person's files in `jobs/`: each job is a
   `<ended>-<id>.json`, which names the account (`by`;
   `stopped_by`: who stopped it), and the `<ended>-<id>.transcript.gz`
   next to it. An admin deletes the bootloader environments the person read in the console's
   bootloader pane → *Snapshots*, or their files in `bootenv/` while ser2netweb is stopped.
6. Notifications already sent stay in the chat or mailbox they went to.

The same steps remove the typed user names that versions up to 2.8.0 recorded for failed
sign-ins (`login_failed` in `audit.log*`, `failed login for …` in `all.log*`, the journal and
the notifications).

**The whole installation:** stop ser2netweb and delete the data directory (keep `tls/` to
reuse the certificate); Docker: `docker compose down -v`. The copies outside it (above: the
journal, the container log, the Windows event log) go by their own rules. Deleting only `config.json` is not
enough: the audit log and the backups stay, and the next admin sees them. See the guide's
[*Configuration & state files*](user-guide/configuration.md).

## For your records (VERBIS, record of processing)

A starting point to fill in; not legal advice, and not a complete record.

| Category | Data | Purpose (fill in) | Recipients | Kept |
|---|---|---|---|---|
| Identity | account names (maybe e-mail addresses) | access control to the serial gateway | your directory / identity provider, if used | until deleted + `backups/` |
| Transaction security | IP addresses, sign-ins and failed sign-ins, web UI requests, changes | information security, audit trail | notification service, if used | log rotation (above) |
| Communication | notification e-mail recipients | sending alerts | your mail server / chat service | until changed |
| Data of the bridged devices | traffic history, trace files, console jobs' transcripts, bootloader environments, MQTT data | (depends on the devices) | MQTT broker and archive destinations, if used | the limits of each (above) |

Fill in the data controller, the people concerned (staff, contractors, …), the legal basis,
transfers abroad (which services, where) and your retention rules.
