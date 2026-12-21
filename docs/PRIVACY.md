# Personal data in ser2netweb

[English](#english) · [Türkçe](#türkçe)

## English

This page lists what ser2netweb stores and sends that can identify a person, how long it is
kept, who can read it, and the settings that change it. It states facts about the software;
whether a deployment meets a law (KVKK, GDPR or another) depends on how it is used and is for
the organisation running it to decide. Nothing here is legal advice.

### What is stored, and for how long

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
| `config.json` | the accounts: user names (an LDAP or SSO name is often an e-mail address or a UPN), roles, local password hashes (scrypt), the two-factor sign-in key of an account that uses it; the LDAP bind DN; the SMTP user name, the sender address, the notification e-mail recipients and Telegram chat id; the names of the REST API tokens; the client address lists of mappings; the remote nodes of *Fleet updates* (their names, addresses and the REST API tokens this node uses there, in plain text) | until changed | admins in Settings (no hashes, secrets masked); operators see the mappings and can export them |
| `backups/` | the `config.json` each change wrote and earlier copies, so also the accounts that were deleted since | the newest 50 (by count: on a busy node hours, on a quiet one for good); with a period under Settings → *Retention*, older ones are deleted, but never the newest 5; besides them up to 10 versions an admin keeps under *Change history*, until they are released | admins: Settings → *Configuration backups* (list with each backup's accounts, download, restore, delete); in *Change history* (passwords, keys and tokens masked): viewers and up the mappings', CAN buses' and port pools' differences (the web page shows viewers which settings differ, not their values; a viewer REST token gets the values, as its `GET` of a mapping does), admins the other settings sections |
| `backups/authors.json` | who wrote each backup: the account name (a REST API token's name, a cluster node's `cluster-peer:NODE/USER`), how (web UI, REST API, cluster, command line, …), the client IP address, the request (method and path) and the time | as long as its backup: an entry goes when its backup is deleted or pruned by *Retention* | operators and up: account, way and time in *Change history*; admins also the IP address and the request |
| `backups/kept.json` | the versions an admin keeps: the note (free text), who kept it (the account name, or a REST API token's name) and when | until the version is released (an entry of a backup that is gone goes at the next change of the file) | everyone who sees *Change history*: the note; operators and up also who and when |
| `all.log`, `all.log.1`–`.5` | sign-ins (account name, role, IP address), failed sign-ins (the account name, or `(unknown user)` for a name that is no account, and the IP address), one line per web UI request (IP address, method, path, status) and per REST API request but the monitoring polls (the same, and the token's name), client connects and disconnects (IP address and port; a TLS client certificate's subject), a copy of each audit record, LDAP / SSO refusals (the name) | rotated at 10 MB, 5 old files kept (about 60 MB): how long that is depends on the traffic; with a period under Settings → *Retention* (off by default), no record older than that many days | the account ser2netweb runs as (not shown in the UI) |
| `audit.log`, `audit.log.1` | time, client IP address, account, action and detail of sign-ins, sign-outs and failed sign-ins (also SSO sign-ins that failed and wrong two-factor codes), failed password changes, refused cluster requests, directory accounts removed for not signing in, configuration changes (a LAN cluster node's change as `cluster-peer:NODE/USER`) (through the REST API: the token's name as the account), console / hex view opens, console sessions that wrote to a device (how many bytes), trace and backup downloads, trace deletions, configuration and audit log exports, REST API requests refused for their token | rotated at 5 MB, 1 old file kept; with a period under Settings → *Retention*, up to 5 old files and no record older than that many days | admins: Settings → *Audit log* (search, filter by user, CSV) |
| `logs/<id>.log` | a mapping's events: client connects and disconnects (IP address and port; a TLS client certificate's subject), errors | 15 days or 100 MB, trimmed hourly (the last 1000 lines stay, a file over the size is cut to 90 MB); with a shorter period under Settings → *Retention*, no line older than that; deleted with the mapping | viewers and up (the mapping's History → Log tab) |
| `logs/can/<bus id>.log` | a CAN bus's events: starts and stops, its services' clients connecting and leaving (IP address and port), lending (the account and address it was lent to), errors | trimmed as a mapping's log; those of a bus that is gone are deleted at the next start | viewers and up (the bus page's Log tab, since 3.8.0) |
| `traces/<id>-<name>` | with a mapping's trace on (off by default), or during a timed recording an operator starts in its History → Trace files tab (`traces/<id>-capture.log`): the traffic itself, whatever the device and its clients send — also what is typed at a device's prompt | 10 MB × 3 old files by default (`trace_max_mb`, `trace_keep`); with a period under Settings → *Retention* (off by default), deleted that many days after their last write; deleted with the mapping, or by an operator in its History → Trace files tab; those of a mapping an import or a restore removed until the next start | operators and up (list, download and delete, audited) |
| `history/<line>/` | the traffic history of every mapping and CAN bus (on by default, since 3.6.0): each session's client address and port, account or token name, role, TLS client certificate's subject, when it began and ended; the line's events with who caused them; and the traffic itself, as it was — what the device sent and what its clients sent to it, also passwords typed at a device's prompt (nothing is redacted), CAN frames | up to its size per line (100 MB by default; Settings → *Traffic history*): the oldest records go first; a deleted mapping's or bus's until an admin deletes it | viewers and up: sessions (with addresses and user names) and line events; operators and up: the traffic (view, search and download, every download audited); admins delete |
| in memory only | sign-in attempt counters (IP address, name), ended sessions, last sign-in per account (read from `audit.log`), when each REST API token was last used, the last two-factor code accepted and the wrong codes per account | until their time window ends or ser2netweb stops | — |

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

### What leaves the host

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
- **Installing an update** (only when an admin clicks *Install*, calls
  `POST /api/v1/updates/install` or runs `ser2netweb --update`; with *Mode*: *Download* the
  download alone already when a release is found): this installation's file of the release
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
  is *Download* relays the release it verified to the other nodes. It downloads, as for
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
  `update-state.json` (a node not heard from for a week is dropped).

- **Notifications** (Settings → *Notifications*, off by default): to the webhook (Slack,
  Microsoft Teams, Discord, Telegram, any JSON service) and/or by e-mail. Every message
  names the host, the instance and the mapping. *Client connected / disconnected* add the
  client's IP address and port; *Failed sign-in to this UI* adds the account name (or
  `(unknown user)`) and the IP address; *Serial device lost* and *Mapping failed to start*
  the error; *Traffic content matched* (a mapping's content rules, none by default) an
  excerpt of the traffic around the match, as it is. *Leave out personal data* sends
  addresses only as their network (`10.0.5.x`, IPv6 /48), no account names and no traffic
  excerpts; *Send each recipient a message of their own* keeps the
  e-mail recipients from seeing each other. Where the data goes (and whether abroad) is up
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
  user name (the claim you set) and the role.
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
- **No telemetry.** ser2netweb makes no connection of its own beyond the ones above: no usage
  statistics, no crash reports, and the update check says nothing about this installation.
  The web UI loads only its own files (no fonts, CDNs or analytics; its
  Content-Security-Policy allows nothing else).

### Settings that keep less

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

### Access requests

To show someone what is recorded about them: Settings → *Audit log*, filter by their
account (and search for their IP address), then *CSV*. On the host, search `all.log*` and
`logs/*.log` for the name and the address, and the journal (`journalctl -u ser2netweb | grep …`)
or `docker logs`.

### Erasing

**One person:**
1. Settings → *Users* → *Delete*. An LDAP / SSO account comes back at the next sign-in while
   the directory still gives it a role: remove it there too.
2. Settings → *Configuration backups* → *Remove it from the backups* (the backups made
   before the deletion still hold the account and its password hash). This also takes the
   account's entries out of `backups/authors.json`, which names who wrote each backup: as
   itself, with its access tokens or through another cluster node (`cluster-peer:NODE/NAME`),
   in any letter case; and its name out of the requests the other entries keep. Those
   versions then show the audit records near their time instead (step 3). It also takes
   the name out of `backups/kept.json` where the account kept a version (the version stays
   kept; a note is kept as written: edit it, or release the version, to remove it); a name
   that only `kept.json` still holds is offered there too. A name that was
   never an account in a backup (such as a user on another cluster node) is not offered
   there: *Delete all backups* removes authors.json with them (but for the versions kept
   under *Change history*: release them first).
3. Logs: ser2netweb doesn't edit its logs; the records go as they rotate (above). To remove them
   sooner, stop ser2netweb and delete or edit `audit.log*` and `all.log*` (that also removes the
   records of everyone else in them: decide by your own rules), and the journal
   (`journalctl --rotate` then `journalctl --vacuum-time=…`) or re-create the container.
4. Traffic history: it is not edited record by record either; its records go as each line's
   size is reached. To remove them sooner, an admin deletes the history of the lines the person
   used (Settings → *Traffic history*, or the line's History tab → *Delete this history*: a
   line that records goes on with an empty one; audited), which removes everyone else's
   records on those lines too.
5. Notifications already sent stay in the chat or mailbox they went to.

The same steps remove the typed user names that versions up to 2.8.0 recorded for failed
sign-ins (`login_failed` in `audit.log*`, `failed login for …` in `all.log*`, the journal and
the notifications).

**The whole installation:** stop ser2netweb and delete the data directory (keep `tls/` to
reuse the certificate); Docker: `docker compose down -v`. The copies outside it (above: the
journal, the container log, the Windows event log) go by their own rules. Deleting only `config.json` is not
enough: the audit log and the backups stay, and the next admin sees them. See the guide's
[*Configuration & state files*](GUIDE.md#configuration--state-files).

### For your records (VERBIS, record of processing)

A starting point to fill in; not legal advice, and not a complete record.

| Category | Data | Purpose (fill in) | Recipients | Kept |
|---|---|---|---|---|
| Identity | account names (maybe e-mail addresses) | access control to the serial gateway | your directory / identity provider, if used | until deleted + `backups/` |
| Transaction security | IP addresses, sign-ins and failed sign-ins, web UI requests, changes | information security, audit trail | notification service, if used | log rotation (above) |
| Communication | notification e-mail recipients | sending alerts | your mail server / chat service | until changed |
| Data of the bridged devices | trace files, MQTT data | (depends on the devices) | MQTT broker, if used | trace limits (above) |

Fill in the data controller, the people concerned (staff, contractors, …), the legal basis,
transfers abroad (which services, where) and your retention rules.

## Türkçe

Bu sayfa, ser2netweb'in bir kişiyi tanımlayabilecek hangi verileri sakladığını ve gönderdiğini,
ne kadar tuttuğunu, kimin okuyabildiğini ve bunu değiştiren ayarları listeler. Yazılımla
ilgili olguları anlatır; bir kurulumun bir yasaya (KVKK, GDPR ya da başka) uyup uymadığı
nasıl kullanıldığına bağlıdır ve buna onu çalıştıran kuruluş karar verir. Buradaki hiçbir şey
hukuki tavsiye değildir.

### Neler, ne kadar süre saklanır

ser2netweb'in yazdığı her şey veri dizinindedir (varsayılan `data/`; Docker: `/data`; systemd:
kaynak kurulumda `/opt/ser2netweb/data`, binary'de ve `.deb` / `.rpm` / AUR paketinde
`/var/lib/ser2netweb`, bir örnekte `/var/lib/ser2netweb/<ad>`; Homebrew:
`$(brew --prefix)/var/ser2netweb`; snap: `/var/snap/ser2netweb/common/data`; Windows servisi:
`C:\ProgramData\ser2netweb`, adlandırılmış bir servis `C:\ProgramData\ser2netweb\<ad>`; 2.9.x'e
kadar aynıları `ser2net` ile; pip / pipx kurulumunda kullanıcının veri klasörü,
`~/.local/share/ser2netweb`, `~/Library/Application Support/ser2netweb` ya da
`%LOCALAPPDATA%\ser2netweb`); tek istisna, servis bir hatayla durduğunda Windows Application
olay günlüğüne yazılan kayıttır. Dizini yalnızca ser2netweb'in çalıştığı hesap okuyabilir
(POSIX `0700`, dosyalar `0600`; Windows: sahip, SYSTEM ve Administrators). İçindeki hiçbir
şey şifrelenmez: gereken makinelerde tam disk şifrelemesi kullanın.

| Nerede | İçindeki kişisel veri | Saklama | Kim görebilir |
|---|---|---|---|
| `config.json` | hesaplar: kullanıcı adları (LDAP ya da SSO adı çoğu zaman bir e-posta adresi ya da UPN'dir), roller, yerel parola hash'leri (scrypt), iki adımlı giriş kullanan bir hesabın anahtarı; LDAP bind DN; SMTP kullanıcı adı, gönderen adresi, bildirim e-posta alıcıları ve Telegram chat id; REST API token'larının adları; eşlemelerin istemci adres listeleri; *Filo güncellemeleri*'nin uzak düğümleri (adları, adresleri ve bu düğümün orada kullandığı REST API token'ları, açık metin olarak) | değiştirilene kadar | Ayarlar'da admin'ler (hash'ler gösterilmez, gizli değerler maskelenir); operator'lar eşlemeleri görür ve dışa aktarabilir |
| `backups/` | her değişikliğin yazdığı `config.json` ve önceki kopyaları; dolayısıyla sonradan silinen hesaplar da | en yeni 50 (sayıya göre: yoğun bir düğümde saatler, sakin birinde süresiz); Ayarlar → *Saklama süresi*'nde bir süre belirlenince daha eskileri silinir, en yeni 5 hiçbir zaman; bunların yanında bir adminin *Değişiklik geçmişi*'nde koruduğu en fazla 10 sürüm, korumaları kaldırılana kadar | admin'ler: Ayarlar → *Yapılandırma yedekleri* (her yedeğin hesaplarıyla liste, indirme, geri yükleme, silme); *Değişiklik geçmişi*'nde (parolalar, anahtarlar ve token'lar maskelenmiş): viewer ve üstü eşlemelerin, CAN hatlarının ve port havuzlarının farklarını (web sayfası viewer'lara hangi ayarların farklı olduğunu gösterir, değerlerini değil; bir viewer REST token'ı, bir eşlemeyi `GET` ile okuduğu gibi değerleri alır), admin'ler diğer ayar bölümlerini |
| `backups/authors.json` | her yedeği kimin yazdığı: hesap adı (bir REST API token'ının adı, bir küme düğümünün `cluster-peer:DÜĞÜM/KULLANICI`), yol (web arayüzü, REST API, küme, komut satırı, …), istemci IP adresi, istek (yöntem ve yol) ve zaman | yedeği kadar: bir kayıt, yedeği silinince ya da *Saklama süresi* ile budanınca gider | operator ve üstü: *Değişiklik geçmişi*'nde hesap, yol ve zaman; admin'ler IP adresini ve isteği de |
| `backups/kept.json` | bir adminin koruduğu sürümler: not (serbest metin), onu kimin koruduğu (hesap adı ya da bir REST API token'ının adı) ve ne zaman | sürümün koruması kaldırılana kadar (artık olmayan bir yedeğin kaydı, dosyanın bir sonraki değişikliğinde gider) | *Değişiklik geçmişi*'ni gören herkes: notu; operator ve üstü kimin ve ne zaman koruduğunu da |
| `all.log`, `all.log.1`–`.5` | girişler (hesap adı, rol, IP adresi), başarısız girişler (hesap adı ya da hesap olmayan bir ad için `(unknown user)` ve IP adresi), her web arayüzü isteği ve izleme sorguları dışında her REST API isteği için bir satır (IP adresi, yöntem, yol, durum; REST API'de token'ın adı da), istemci bağlanma ve kopmaları (IP adresi ve port; TLS istemci sertifikasının konusu), her denetim kaydının bir kopyası, LDAP / SSO retleri (ad) | 10 MB'ta döner, 5 eski dosya tutulur (yaklaşık 60 MB): bunun ne kadar süre olduğu trafiğe bağlıdır; Ayarlar → *Saklama süresi*'nde bir süre belirlenince (varsayılan kapalı) o kadar günden eski kayıt kalmaz | ser2netweb'in çalıştığı hesap (arayüzde gösterilmez) |
| `audit.log`, `audit.log.1` | girişlerin, çıkışların ve başarısız girişlerin (başarısız SSO girişleri ve yanlış iki adımlı giriş kodları da), başarısız parola değişikliklerinin, reddedilen küme isteklerinin, giriş yapmadığı için kaldırılan dizin hesaplarının, yapılandırma değişikliklerinin (bir LAN cluster düğümünün değişikliği `cluster-peer:DÜĞÜM/KULLANICI` olarak) (REST API üzerinden: hesap olarak token'ın adı), konsol / hex görünümü açılışlarının, cihaza yazan konsol oturumlarının (kaç bayt), trace ve yedek indirmelerinin, trace silmelerinin, yapılandırma ve denetim kaydı dışa aktarmalarının, token'ı yüzünden reddedilen REST API isteklerinin zamanı, istemci IP adresi, hesabı, işlemi ve ayrıntısı | 5 MB'ta döner, 1 eski dosya tutulur; Ayarlar → *Saklama süresi*'nde bir süre belirlenince en fazla 5 eski dosya ve o kadar günden eski kayıt kalmaz | admin'ler: Ayarlar → *Denetim kaydı* (arama, kullanıcıya göre filtre, CSV) |
| `logs/<id>.log` | bir eşlemenin olayları: istemci bağlanma ve kopmaları (IP adresi ve port; TLS istemci sertifikasının konusu), hatalar | 15 gün ya da 100 MB, saatte bir kırpılır (son 1000 satır kalır, boyutu aşan dosya 90 MB'a kısaltılır); Ayarlar → *Saklama süresi*'nde daha kısa bir süre belirlenince ondan eski satır kalmaz; eşlemeyle birlikte silinir | viewer ve üstü (eşlemenin Geçmiş → Günlük sekmesi) |
| `logs/can/<hat kimliği>.log` | bir CAN hattının olayları: başlatma ve durdurmalar, servislerinin istemcilerinin bağlanma ve kopmaları (IP adresi ve port), ödünç verme (ödünç verildiği hesap ve adres), hatalar | bir eşlemenin günlüğü gibi kırpılır; artık olmayan bir hattınki sonraki açılışta silinir | viewer ve üstü (hat sayfasının Günlük sekmesi, 3.8.0'dan beri) |
| `traces/<id>-<ad>` | bir eşlemenin trace'i açıkken (varsayılan kapalı) ya da bir operator'ın Geçmiş → Dosyaya kayıt sekmesinde başlattığı süreli kayıt sırasında (`traces/<id>-capture.log`): trafiğin kendisi, cihazın ve istemcilerinin gönderdiği her şey — bir cihazın komut isteminde yazılanlar da | varsayılan 10 MB × 3 eski dosya (`trace_max_mb`, `trace_keep`); Ayarlar → *Saklama süresi*'nde bir süre belirlenince (varsayılan kapalı) son yazılmalarından o kadar gün sonra silinir; eşlemeyle birlikte ya da bir operator tarafından Geçmiş → Dosyaya kayıt sekmesinde silinir; bir içe aktarma ya da geri yüklemenin kaldırdığı eşlemeninkiler sonraki açılışa kadar kalır | operator ve üstü (listeleme, indirme ve silme, denetim kaydına yazılır) |
| `history/<hat>/` | her eşlemenin ve CAN hattının trafik geçmişi (3.6.0'dan beri varsayılan açık): her oturumun istemci adresi ve portu, hesap ya da token adı, rolü, TLS istemci sertifikasının konusu, ne zaman başlayıp bittiği; hattın olayları ve onlara kimin yol açtığı; ve trafiğin kendisi olduğu gibi — cihazın gönderdikleri ve istemcilerinin ona gönderdikleri, bir cihazın komut isteminde yazılan parolalar da (hiçbir şey maskelenmez), CAN çerçeveleri | hat başına boyutuna kadar (varsayılan 100 MB; Ayarlar → *Trafik geçmişi*): önce en eski kayıtlar gider; silinmiş bir eşleme ya da hattınki bir admin silene kadar | viewer ve üstü: oturumlar (adresler ve kullanıcı adlarıyla) ve hat olayları; operator ve üstü: trafik (görme, arama ve indirme; her indirme denetim kaydına yazılır); admin'ler siler |
| yalnızca bellekte | giriş denemesi sayaçları (IP adresi, ad), sonlandırılmış oturumlar, her hesabın son girişi (`audit.log`'dan okunur), her REST API token'ının son kullanımı, hesap başına kabul edilen son iki adımlı giriş kodu ve yanlış kodlar | zaman penceresi bitene ya da ser2netweb durana kadar | — |

Başarısız girişler, token'ı yüzünden reddedilen REST API istekleri, konsol / hex görünümü
açılışları ve cihaza yazan konsol oturumları bir sınıra kadar tek tek yazılır (10
dakikada 20 başarısız giriş), sonrası tek bir kayıtta toplanır. 2.8.0'a kadar başarısız bir
giriş, kullanıcı adını yazıldığı gibi kaydediyordu (yanlış alana yazılmış bir parola
olabilir); 2.8.1 bunun yerine `(unknown user)` yazar, ama eski kayıtlar yeniden yazılmaz —
aşağıda *Silme*'ye bakın.

**Veri dizini dışındaki kopyalar.** `all.log`'un her satırı stdout'a da yazılır: systemd
altında journal tutar (`journalctl -u ser2netweb`; root ile `systemd-journal` ve `adm` grupları
okuyabilir, journal'ın kendi saklama süresiyle), Docker altında container log'u (container
silinene kadar; compose'da `logging:` ile sınırlayın). Windows servisi stdout'a bir şey
yazmaz.

**Tarayıcı** cookie tutar: oturum (imzalıdır, şifreli değildir: hesap adını içerir; bir giriş
ne kadar sürüyorsa — varsayılan 8 saat, Ayarlar → *Web arayüzü erişimi*), CSRF token'ı (aynı
süre), dil (1 yıl), bir SSO girişi sırasında onun durumu (10 dakika) ve iki adımlı girişte
parola ile kod arasında hesap adı (5 dakika). `localStorage` temayı
ve panonun filtresini tutar. Başka bir sitenin cookie'si ya da betiği kullanılmaz.

**Arayüzde gösterilenler:** pano, bağlı her istemcinin IP adresini ve portunu her role,
hesabı olmayan açık erişim ziyaretçilerine de gösterir; REST API'nin durum yanıtı da
(token'la) gösterir. Bir reverse proxy arkasında, Ayarlar → *Reverse proxy* → *Güvenilen
proxy'ler*'de listelenmedikçe her yerde kaydedilen adres proxy'ninkidir.

### Host dışına neler çıkar

Yalnızca sizin kurduğunuz şeyler ve güncelleme kontrolü; web arayüzünün kendisi dışında
başka hiçbiri varsayılan olarak açık değildir.

- **Güncelleme kontrolü** (Ayarlar → *Güncellemeler*, 3.3.0'dan beri varsayılan açık):
  açılıştan 15 ila 45 dakika sonra, sonra her 24 saatte bir (*Kontrol aralığı*, üstüne
  rastgele en çok bir saat) GitHub'ın API'sine (`api.github.com`) ser2netweb'in en son sürümü
  için tek bir HTTPS isteği. İstekte `User-Agent: ser2netweb`, önceki yanıtın ETag'i
  (`If-None-Match`) ve GitHub'ın API başlıkları vardır, başka hiçbir şey yoktur: sürüm yok,
  kurulum kimliği yok, host adı yok, yapılandırmadan ya da kullanımdan hiçbir şey yok.
  Yalnızca o sürüm bu sürümden yeniyse: `github.com`'dan (GitHub'ın dosya deposundan sunulur)
  onun `update-manifest.json` ve `SHA256SUMS` dosyaları ve manifestonun onayı (attestation)
  için bir API isteği daha; bu istek her kurulum için aynıdır, yani hangi tür kurulumun
  sorduğunu söylemez. Kaynak olarak bir klasör ya da web sunucusu ayarlanınca (Ayarlar →
  *Güncellemeler* → *Kaynaklar*) onun yerine o okunur ve *Bir klasörün ya da web sunucusunun
  dosyalarını GitHub'daki sürümle karşılaştır* işareti kaldırılmadıkça GitHub'daki aynı
  sürümün manifestosuyla karşılaştırılır (`github.com`'a bir istek). GitHub (ve aradaki bir
  proxy, `HTTPS_PROXY`) her ziyarette olduğu gibi bu sunucunun IP adresini ve zamanı görür;
  GitHub'ın gizlilik bildirimi geçerlidir. Kontrol hiçbir şey indirmez ya da kurmaz. Kapatmak
  için: Ayarlar → *Güncellemeler* → *Mod*: *Kapalı: kontrol etme*, ya da `config.json`'da
  `"updates": {"mode": "off"}` (ardından `ser2netweb --reload`); kapalıyken hiçbir şey
  gönderilmez. `ser2netweb --check-update` çalıştırdığınızda bir kez kontrol eder, kapalıyken
  de. İsteğe bağlı *Yeni ser2netweb sürümü* bildirimi diğerleri gibi gider (aşağıda).
- **Bir güncellemeyi kurmak** (yalnızca bir admin *Kur*'a tıkladığında,
  `POST /api/v1/updates/install` çağırdığında ya da `ser2netweb --update` çalıştırdığında;
  *Mod*: *İndir* seçiliyse yalnızca indirme, bir sürüm bulunur bulunmaz): sürümün bu kuruluma
  ait dosyası `github.com`'dan alınır ve GitHub'ın API'sine o dosyanın onayı (attestation)
  sorulur. İki istek de dosyayı adlandırır; yani GitHub o zaman hangi tür kurulumun sorduğunu
  da görür (Windows exe'si, CPU'suna göre Linux binary'si, Python wheel'i); yine sürüm yok,
  kimlik yok, yapılandırmadan hiçbir şey yok ve aynı `User-Agent: ser2netweb`. Kaynaklar bir
  kontroldeki gibi sorulur; Linux servisinin kurulum programı da kendi doğruladıkları için
  GitHub'a bir kez daha sorar. Kaynak bir klasörse hiçbir şey gönderilmez; kaynak bir web
  sunucusuysa dosya isteğini o görür. Bir pip kurulumunu pip günceller; onun istekleri
  pip'in kendi istekleridir: ayarlı olduğu paket dizinine (varsayılan PyPI), Python sürümünü
  ve sistemi adlandıran pip User-Agent'ıyla. Bir kurulumu kimin istediği ve doğrulanamayan
  bir sürümü kimin onayladığı denetim kaydındadır; onay, güncelleme bitene kadar veri
  klasöründeki `updates/staged/` içinde de durur.
- **LAN cluster üzerinden güncellemeler** (yalnızca LAN cluster açıkken): *Mod*'u *İndir*
  olan bir düğüm, doğruladığı sürümü diğer düğümlere aktarır. Diğer düğümlerin kurulumlarının
  aldığı dosyaları kendisi için olduğu gibi indirir ve GitHub'a onların onaylarını sorar;
  yani GitHub o zaman bu adresin arkasında hangi tür kurulumlar olduğunu da görür. Bunları
  veri klasöründe `updates/relay/` içinde saklar (yalnızca en yeni sürümü). Kaynağı başka bir
  düğüm olan bir düğüm (`peer <düğüm>`) GitHub yerine o düğüme sorar; yalnızca yerel ağda ve
  cluster anahtarıyla imzalı olarak: sürümün manifestosunu, `SHA256SUMS`'unu ve kendi
  kurulumunun dosyasını. Aktaran düğüm hangi dosyayı hangi adrese gönderdiğini kaydeder. Her
  düğümün diğer düğümlere (anahtarla) verdiği yanıt artık kurulumunun bir sürümün hangi
  dosyasını aldığını ve kurulum programının türünü de söyler. Aktaran düğümün GitHub'a
  istekleri dışında bunların hiçbiri yerel ağın dışına çıkmaz. Bir küme dağıtımı (bir
  admin'in *Düğümleri güncelle…*'si) sorduğu her düğüme, cluster anahtarıyla imzalı olarak,
  sürümü, dağıtımın kimliğini, admin'in hesabını ve düğümün adını gönderir; o düğümün
  denetim kaydı bunları tutar. Dağıtımı yöneten düğüm, düğümlerin adlarını, adreslerini,
  sürümlerini ve durumlarını bir sonraki dağıtıma kadar `updates/rollout.json` içinde tutar.
  Her düğümün diğer düğümlere yanıtı, kurulum programının onu yeniden başlatıp
  başlatmadığını, son kurulumunun nasıl bittiğini ve böyle bir isteği kabul edip etmediğini
  de söyler. 3.5.0'dan beri güncelleme halkasını da (erken ya da ana) ve kurulumu kendisinde
  başarısız olan sürümleri (nedenini değil) söyler; ana halkadaki bir düğüm erken halka
  düğümlerinin adlarını, sürümlerini, son kurulumlarını, başarısız sürümlerini ve onlardan en
  son ne zaman ses geldiğini `update-state.json` içinde tutar (bir haftadır ses gelmeyen
  düğüm silinir).

- **Bildirimler** (Ayarlar → *Bildirimler*, varsayılan kapalı): webhook'a (Slack, Microsoft
  Teams, Discord, Telegram, herhangi bir JSON servisi) ve/veya e-postayla. Her mesaj host'u,
  kurulumu ve eşlemeyi adlandırır. *İstemci bağlandı / bağlantısı kesildi* istemcinin IP
  adresini ve portunu; *Bu arayüzde başarısız giriş denemesi* hesap adını (ya da
  `(unknown user)`) ve IP adresini; *Seri cihaz kayboldu* ve *Eşleme başlatılamadı* hatayı;
  *Trafik içeriği eşleşti* (bir eşlemenin içerik kuralları, varsayılan olarak hiç yok)
  trafikten eşleşmenin çevresindeki bir alıntıyı olduğu gibi ekler. *Kişisel verileri gönderme* adresleri yalnızca ağlarıyla (`10.0.5.x`, IPv6 /48)
  gönderir, hesap adlarını ve trafik alıntılarını hiç göndermez; *Her alıcıya ayrı bir mesaj gönder* e-posta
  alıcılarının birbirini görmesini önler. Verinin nereye (ve yurt dışına) gideceği
  seçtiğiniz servise bağlıdır.
- **Syslog (RFC 5424)** (Ayarlar → *Syslog (RFC 5424)*, varsayılan kapalı): seçilen akışları
  (*audit* denetim kayıtları, *alerts* uyarılar ve/veya *system* `all.log` satırları) UDP, TCP
  ya da TLS üzerinden ayarladığınız toplayıcıya aktarır. Her ileti host/kurulum adını ve akışa
  ait yapılandırılmış alanları taşır. *Syslog iletilerinde kişisel verileri gönderme*, IP
  adreslerini yalnızca ağlarıyla (`10.0.5.x`, IPv6 /48) gönderir, hesap adlarını ve trafik
  alıntılarını çıkarır. UDP ya da düz TCP üzerinden kayıtlar ağda şifresiz gider; güvenilmeyen
  ağlarda TLS (sertifika doğrulaması varsayılan açık) kullanın.
- **LDAP girişi:** kullanıcı adı ve parola ayarladığınız dizin sunucusuna gider; rolü seçmek
  için grupları okunur. Yalnızca ad ve rol saklanır.
- **SSO (OIDC) girişi:** tarayıcı kimlik sağlayıcıya gider; ser2netweb yalnızca kullanıcı adını
  (ayarladığınız claim) ve rolü saklar.
- **MQTT / Sparkplug** (eşleme başına, varsayılan kapalı): cihazın verisi broker'a gider.
- **LAN cluster** (varsayılan kapalı): yerel ağda imzalı UDP beacon'ları (kurulum kimliği,
  adı — ayarlanmamışsa host adı —, web arayüzü adresi, host'un en çok 32 IPv4 adresi, bir
  açılış kimliği ve zaman); anahtarı olan düğümler birbirinin eşlemelerini ve istemci
  sayılarını görür, istemci adreslerini görmez; bir eşin değiştirdiği düğümün denetim kaydı
  o eşi ve kullanıcısını adlandırır (`cluster-peer:DÜĞÜM/KULLANICI`).
- **Filo güncellemeleri** (yalnızca bir admin'in orada eklediği uzak düğümler için ve
  yalnızca bir admin sayfayı açıkken ya da orada bir işlem yaparken): o düğümlerin REST
  API'sine, girilen adrese, her biri için saklanan token'la (`Authorization: Bearer`)
  istekler — HTTPS üzerinden onaylanan sertifikaya, düz HTTP üzerinden yalnızca *Bu ağa
  güveniyorum* ile işaretlenen bir düğüme (token yolda okunabilir). Düğümün ne çalıştırdığını
  ve güncelleme kontrolünün ne bulduğunu sorar, admin'in tıkladığını yapar (kontrol, onay,
  kurulum); düğümün denetim kaydı bunları token'ın adıyla yazar. *Düğümde oluştur*, bir
  admin'in yazdığı kullanıcı adını, parolayı ve iki adımlı giriş kodunu bir token
  oluşturulsun diye o düğüme bir kez gönderir; burada saklanmaz, log'a yazılmaz. Token'lar
  düğüm kaldırılana kadar `config.json`'da (açık metin olarak: gönderilirler) ve
  `backups/`'ta tutulur.
- **Ağ taraması** (Filo güncellemeleri → *Ağı tara…*, yalnızca bir admin başlatınca): girilen
  aralığın her adresine (en çok 256, özel, link-local ya da loopback bir ağdan) en çok dört
  portta, HTTPS ve HTTP üzerinden birer `GET /api/v1/health` isteği — token yok, parola yok,
  `User-Agent: ser2netweb`. Orada yanıt veren her şey bu düğümün adresini görür; ser2netweb
  olarak yanıt verenlerin listesi bir sonraki taramaya kadar bellekte kalır; denetim kaydı
  kimin hangi aralığı taradığını yazar (`fleet_scan`).
- **Trafik geçmişi** (3.6.0'dan beri varsayılan açık): hiçbir parçası host'tan kendiliğinden
  çıkmaz. Biri onu indirdiğinde (Geçmiş sekmesi, `GET /api/v1/history/.../export`; her indirme
  kim, hangi hat, hangi aralık ve biçimle denetim kaydındadır) ya da REST API üzerinden
  okuduğunda çıkar; *Geçmiş: okuma* kapsamlı bir token'la da (bir toplayıcı). *history_paused*,
  *history_gap* ve *history_broken* bildirimleri hattı ve nedeni bildirir, trafiği değil. Bir
  indirme hattın tuttuğunu içerir: istemci adresleri, kullanıcı adları ve trafiğin kendisi,
  bir cihaza yazılan parolalar dahil. LAN cluster'ın başka bir düğümü ve bu düğümü, burada
  *Geçmiş: okuma* kapsamı olan bir token'la *Filo güncellemeleri*'ne eklemiş bir düğüm (yalnızca
  bu: kapsamı olmayan bir token, rolü ne olursa olsun, ondan hiçbir şey okuyamaz) de onu kendi
  oturum açmış kullanıcıları için okur (3.6.0: oradaki Tüm geçmiş sayfası, bir hattın Geçmiş
  sekmesi): cluster isteği o düğümün kullanıcısını ve rolünü bildirir, bu düğüm onlara kendi
  kurallarını uygular ve bir indirmeyi `cluster-peer:<düğüm>/<kullanıcı>` olarak kaydeder;
  filo isteği o düğümün kullanıcısını bildirir (`X-Ser2net-Acting-User`), bir indirmeyle onun
  beyanı olarak kaydedilir; bir cluster düğümünün oturum araması oturumların adreslerini ve
  kullanıcı adlarını görür. Düz HTTP sunan cluster düğümleri arasında ağda açık metin olarak
  gider.
- **Trafik geçmişinin arşiv hedefleri** (Ayarlar → *Trafik geçmişi* → *Arşiv hedefleri*,
  varsayılan olarak hiçbiri; yalnızca adminler): bir adminin eklediği her hedef, hatlarının
  geçmişini dosya dosya alır ve dosyaları tuttuğu sürece tutar (ser2netweb orada hiçbir şeyi
  silmez): bir indirmenin içereceği şeyi — istemci adresleri, kullanıcı adları, trafiğin
  kendisi, bir cihaza yazılan parolalar dahil — seçilen biçimde, hattı, düğümü ve hattın zincir
  başını belirten bir `.sha256` dosyasıyla. Bu bilgisayardaki bir klasöre (bağlanmış bir ağ
  paylaşımı onu öteye gönderir), bir SFTP sunucusuna (ana makine anahtarını bir admin
  onaylar), bir FTPS ya da HTTPS (WebDAV, S3 uyumlu) sunucusuna (sertifika denetlenir), bir SMB
  paylaşımına (şifreli) ya da — yalnızca *Bu ağa güveniyorum* ile — düz FTP'ye, şifrelemesiz
  SMB'ye ya da `http://` adresine gider; bu sonuncularda yoldaki herkes onu okuyabilir.
  *Yapılandırma yedekleri de* ile bir hedef, her değiştiğinde `config.json`'u da alır:
  hesapların parola özetleri, API token'larının özetleri, içindeki diğer sırlar (hedeflerin
  kimlik bilgileri de; indirilen bir yedekte olduğu gibi oturum anahtarı olmadan) —
  **yalnızca şifrelenmiş olarak**, adminin yedek parolasının verdiği anahtar çiftine (X25519,
  AES-256-GCM; düğümde yalnızca açık anahtarı saklanır, bu yüzden oradaki hiçbir şey — ne veri
  klasörünün bir kopyası ne de indirilen bir yedek — bir yedeğin şifresini çözemez, yalnızca
  parola çözebilir; her yedek ayrıca parolanın verdiği ikinci bir anahtarla mühürlenir, böylece
  bir hedef yedek üretemez). Verinin bundan sonra
  nerede (ve yurt dışında olup olmadığı) seçtiğiniz hedefe bağlıdır. Bir hedefin her
  değişikliği denetim kaydındadır; *archive_failing* ve *archive_behind* bildirimleri hedefi ve
  hattı bildirir, trafiği değil.
- **Telemetri yok.** ser2netweb yukarıdakiler dışında kendiliğinden bağlantı kurmaz: kullanım
  istatistiği yok, çökme raporu yok; güncelleme kontrolü de bu kurulum hakkında hiçbir şey
  söylemez. Web arayüzü yalnızca kendi dosyalarını yükler (font, CDN ya da analitik yok;
  Content-Security-Policy başka bir şeye izin vermez).

### Daha az tutan ayarlar

| Ayar | Etkisi | Varsayılan |
|---|---|---|
| Ayarlar → *Denetim kaydı* → *all.log'daki web arayüzü istekleri* | yalnızca değişiklikler ve reddedilen istekler, ya da hiçbiri | her sayfa ve değişiklik |
| `SER2NETWEB_LOG_STDOUT=off` (systemd: `ser2netweb.service` ve `ser2netweb@.service`'te yorum satırı olarak; `ser2netweb-standalone.service`'e `systemctl edit` ile ekleyin) | log satırları yalnızca `all.log`'da, journal / Docker kopyası yok | açık |
| Ayarlar → *Bildirimler* → *Kişisel verileri gönderme* | adresler ağlarıyla, hesap adları ve trafik alıntıları yok | kapalı |
| Ayarlar → *Bildirimler* → *Her alıcıya ayrı bir mesaj gönder* | her alıcıya ayrı e-posta | kapalı |
| Ayarlar → *Syslog (RFC 5424)* → *Syslog iletilerinde kişisel verileri gönderme* | IP adresleri ağlarıyla, hesap adları ve trafik alıntıları yok | kapalı |
| Ayarlar → *Saklama süresi* | o kadar günden eski log kaydı, yedek ya da trace kalmaz | kapalı |
| Ayarlar → *Trafik geçmişi* → bir hattın boyutu ya da *kapalı* (Geçmiş sekmesinde de; admin'ler) | o hattın oturumlarının ve trafiğinin daha küçük bir geçmişi ya da hiç geçmişi (kaydettikleri orada silinene kadar kalır). Bu ayarlar `config.json`'ın `history` bölümündedir; 3.5 ve öncesi onu ilk kayıtta siler: 3.5 ya da öncesi bir değişiklik kaydettikten sonra düğüm yeniden yükseltildiğinde her hat, bir admin'in kapattığı bir hat da, yeniden kapatılana kadar varsayılan boyutla yeniden kaydeder | hat başına 100 MB, açık |
| Ayarlar → *Kullanıcılar* → *Giriş yapılmayan LDAP / OIDC hesaplarını kaldırma süresi* | kullanılmayan dizin hesapları kaldırılır (bir admin, yerel bir hesap ya da son hesaplar hiçbir zaman) | kapalı |
| Ayarlar → *Web arayüzü erişimi* → *Giriş bilgilendirmesi* | giriş sayfasında bir bildirim (ör. aydınlatma metni) ve bağlantısı | yok |
| Ayarlar → *Güncellemeler* → *Mod*: *Kapalı: kontrol etme* | güncelleme kontrolü yok: GitHub'a hiçbir şey gönderilmez | açık (*Bildir*: günde bir kez) |
| Ayarlar → *Güncellemeler* → *Bir klasörün ya da web sunucusunun dosyalarını GitHub'daki sürümle karşılaştır* işaretsiz | kaynak bir klasör ya da web sunucusuyken GitHub'a hiçbir şey gönderilmez | işaretli |

### Erişim talepleri

Birine hakkında neyin kaydedildiğini göstermek için: Ayarlar → *Denetim kaydı*, hesabına göre
filtreleyin (ve IP adresini arayın), sonra *CSV*. Makinede `all.log*` ve `logs/*.log`
dosyalarında adı ve adresi, journal'da (`journalctl -u ser2netweb | grep …`) ya da
`docker logs`'ta arayın.

### Silme

**Bir kişi:**
1. Ayarlar → *Kullanıcılar* → *Sil*. Bir LDAP / SSO hesabı, dizin ona hâlâ bir rol veriyorsa
   bir sonraki girişte geri gelir: onu orada da kaldırın.
2. Ayarlar → *Yapılandırma yedekleri* → *Yedeklerden çıkar* (silmeden önce alınan yedekler
   hesabı ve parola hash'ini hâlâ içerir). Bu, hesabın kayıtlarını her yedeği kimin yazdığını
   tutan `backups/authors.json`'dan da çıkarır: kendisi olarak, erişim token'larıyla ya da
   başka bir küme düğümü üzerinden (`cluster-peer:DÜĞÜM/AD`), harf büyüklüğüne bakmadan; adını
   da diğer kayıtların tuttuğu isteklerden çıkarır. O sürümler bundan sonra zamanlarına yakın
   denetim kayıtlarını gösterir (3. adım). Hesabın bir sürümü koruduğu yerde adını
   `backups/kept.json`'dan da çıkarır (sürüm korunmaya devam eder; not yazıldığı gibi kalır:
   onu kaldırmak için notu düzenleyin ya da sürümün korumasını kaldırın); yalnızca
   `kept.json`'da kalmış bir ad da orada sunulur. Hiçbir yedekte hesap olmamış bir ad (başka
   bir küme düğümündeki bir kullanıcı gibi) orada sunulmaz: *Tüm yedekleri sil* authors.json'u
   da onlarla birlikte siler (*Değişiklik geçmişi*'nde korunan sürümler hariç: önce
   korumalarını kaldırın).
3. Log'lar: ser2netweb log'larını düzenlemez; kayıtlar döndükçe gider (yukarıda). Daha erken
   kaldırmak için ser2netweb'i durdurun ve `audit.log*` ile `all.log*` dosyalarını silin ya da
   düzenleyin (bu, içlerindeki herkesin kayıtlarını da kaldırır: kendi kurallarınıza göre
   karar verin); journal için `journalctl --rotate` ardından `journalctl --vacuum-time=…`,
   Docker'da container'ı yeniden oluşturun.
4. Trafik geçmişi: o da kayıt kayıt düzenlenmez; kayıtları her hattın boyutu dolduğunda gider.
   Daha erken kaldırmak için bir admin, kişinin kullandığı hatların geçmişini siler (Ayarlar →
   *Trafik geçmişi* ya da hattın Geçmiş sekmesi → *Bu geçmişi sil*: kayıt yapan bir hat boş bir
   geçmişle sürer; denetim kaydına yazılır); bu, o hatlardaki herkesin kayıtlarını da kaldırır.
5. Önceden gönderilmiş bildirimler gittikleri sohbette ya da posta kutusunda kalır.

Aynı adımlar, 2.8.0'a kadarki sürümlerin başarısız girişler için kaydettiği yazılmış
kullanıcı adlarını da kaldırır (`audit.log*`'da `login_failed`, `all.log*`'da
`failed login for …`, journal ve bildirimler).

**Tüm kurulum:** ser2netweb'i durdurun ve veri dizinini silin (sertifikayı yeniden kullanmak için
`tls/`'i bırakın); Docker: `docker compose down -v`. Dizinin dışındaki kopyalar (yukarıda:
journal, container log'u, Windows olay günlüğü) kendi kurallarıyla gider. Yalnızca
`config.json`'u silmek yetmez:
denetim kaydı ve yedekler kalır ve sonraki admin onları görür. Rehberin
[*Yapılandırma & durum dosyaları*](tr/REHBER.md#yapılandırma--durum-dosyaları) bölümüne bakın.

### Kayıtlarınız için (VERBIS, işleme kaydı)

Doldurmanız için bir başlangıç; hukuki tavsiye değildir, eksiksiz bir kayıt da değildir.

| Kategori | Veri | Amaç (doldurun) | Alıcılar | Saklama |
|---|---|---|---|---|
| Kimlik | hesap adları (e-posta adresi olabilir) | seri ağ geçidine erişimin yönetimi | kullanılıyorsa dizininiz / kimlik sağlayıcınız | silinene kadar + `backups/` |
| İşlem güvenliği | IP adresleri, girişler ve başarısız girişler, web arayüzü istekleri, değişiklikler | bilgi güvenliği, denetim izi | kullanılıyorsa bildirim servisi | log dönüşü (yukarıda) |
| İletişim | bildirim e-posta alıcıları | uyarıların gönderilmesi | posta sunucunuz / sohbet servisiniz | değiştirilene kadar |
| Bağlanan cihazların verisi | trace dosyaları, MQTT verisi | (cihazlara bağlı) | kullanılıyorsa MQTT broker | trace sınırları (yukarıda) |

Veri sorumlusunu, ilgili kişi gruplarını (personel, yükleniciler, …), hukuki sebebi, yurt
dışına aktarımları (hangi servisler, nerede) ve kendi saklama kurallarınızı doldurun.
