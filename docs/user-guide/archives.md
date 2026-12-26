---
title: "Archive destinations: SFTP, FTPS, SMB, WebDAV, S3"
description: "Send each line's traffic history file after file to a folder, SFTP, FTPS, SMB, WebDAV or S3-compatible storage, and encrypted configuration backups."
---

**🌐 [Türkçe](../tr/kilavuz/archives.md) · [English](archives.md)**

# Archive destinations

*Settings → Traffic history → Archive destinations…* (admins) sends each line's history to
folders and servers elsewhere, file after file, so that it is kept longer than the line's
circular store keeps it, and off this node. Each destination:

![Archive destinations: a folder that has had its first upload and an SFTP server waiting for its schedule](../screenshots/11-archive.png)

| Kind | Where | Notes |
|---|---|---|
| Folder | a folder of this computer: a disk, a mounted SMB or NFS share; on Windows also a UNC path (`\\server\share\folder`) | the account ser2netweb runs as must be able to write there. Files are `0640`, never outside the folder: no folder is made through a symbolic link (or a Windows junction), and a planted link or second hard link at a temporary name is refused. On Windows only a drive's path (`D:\archive`) goes without **Authenticate as the service account**; a UNC path (also `\\?\UNC\…`) needs it ticked: Windows signs in to that server with this computer's own account, so point it only at a server of your own. A path without a drive or a server (`\archive`, `/archive`) is no full path, on every Python |
| SFTP | a server over SSH; a password or a private key (OpenSSH, also with a passphrase, or PEM) | the **host key is pinned**: *Test connection* shows the server's fingerprint, an admin compares it with the server's own (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`) and confirms it; nothing is sent before, and a server that shows another key later is refused (and says so) until its new key is confirmed in the destination's form, with the password and keys typed again (a stored secret goes only to the server it was confirmed for); another server name or port typed there has its own key to confirm. No SSH agent, no `~/.ssh/config`, no Kerberos. SHA-1 RSA signatures (`ssh-rsa`) are not accepted (asyncssh 2.25 on): a server with only an RSA host key that it signs only that way (OpenSSH before 7.2 or Dropbear before 2020.79, for example on an old NAS) has *no host key type in common*, and an RSA private key is refused there — [Troubleshooting](troubleshooting.md#an-sftp-archive-destination-says-no-host-key-type-in-common-with-the-server). Runs in a thread of its own, off the event loop. Needs `asyncssh` and `bcrypt` (`pip install "ser2netweb[sftp]"`; the executables, the image and the package repositories' `.deb`/`.rpm` have both; Homebrew includes `asyncssh` without `bcrypt`, so passwords, unencrypted OpenSSH keys and PEM/PKCS#8 keys work there; loaded only once an SFTP destination is used) |
| FTPS | FTP with explicit TLS (`AUTH TLS`), the data channel protected too; implicit FTPS (port 990) is not supported | the certificate is checked against the system's CAs, or a CA file of this computer (a private CA) |
| FTP | plain FTP | only with **I trust this network**: the password and the files cross the network in clear |
| SMB | a Windows or Samba share (`share/folder`) with a user name and a password (never this computer's own sign-in) | SMB 3 encryption required unless *I trust this network* is ticked. DFS referrals are not followed: name the server and share that hold the folder. Needs `smbprotocol` (`pip install "ser2netweb[smb]"`; the executables, the image, `.deb`/`.rpm` and Homebrew include it). Tested so far against a simulated server only: reports from real Windows and Samba servers are welcome |
| WebDAV | an `https://` folder (Nextcloud, ownCloud, a NAS) | basic authentication over TLS; MKCOL, PUT, MOVE without overwriting |
| S3-compatible | AWS S3, MinIO, Ceph, Wasabi, Backblaze B2, Cloudflare R2 … : endpoint, region, bucket, key prefix, access key and secret key | requests signed with AWS Signature Version 4; path-style or virtual-hosted addressing. Every PUT is conditional (`If-None-Match: *`), so an object is never replaced, also with a key that may only write (`s3:PutObject`; its `HEAD` answers 403, which counts as "not there"), and carries its SHA-256 (`x-amz-meta-sha256`): a PUT sent again after its answer was lost finds its own object. With a key that may only write that can't be told, so the file goes again under another name (a duplicate, never a gap). A store that ignores the header (an old Ceph or MinIO) replaces an object of the same name: give such a key `s3:GetObject` too, so a name taken is seen. Each file goes in a single PUT (no multipart upload): the store's limit for one PUT (5 GB on AWS S3) is the largest file |

A kind whose package is missing is listed as unavailable, with the command that installs it.

**A folder under the systemd service:** the service may write only in its data folder
(`ProtectSystem=strict` in the units of the packages, `ser2netweb-install.sh` and the source
checkout), whatever the account's rights are. Allow the archive's folder with
`sudo systemctl edit ser2netweb`, these lines, then `sudo systemctl restart ser2netweb`:

```ini
[Service]
ReadWritePaths=/mnt/archive
```

(`ReadWritePaths=-/mnt/archive` lets the service start also while the folder is not there.)

**A share that is not mounted:** once a folder destination has had a file, its folder is
expected to be there. When it is gone (the NAS was not up yet when this computer started), the
round fails and says so, instead of writing to this computer's disk under the mount point; the
lines keep their place and go on once the share is back. For that, name a folder inside the
share (`/mnt/nas/ser2netweb`), not the mount point itself. To begin a new archive in the same
place, make the folder again by hand.

**Which folders a folder destination may use** (since 3.6.1): by default any folder the
account can write. Whoever runs the machine can narrow that to a list of folders (and what
is inside them), in `config.json` or in the environment, never from the web UI or the REST
API, so an admin of the web UI can't point the archive at the system's own folders:

```json
"history": {"archive": {"allowed_folders": ["/mnt/archive", "/srv/s2n"], "destinations": []}}
```

or `SER2NETWEB_ARCHIVE_FOLDERS=/mnt/archive:/srv/s2n` (on Windows separated by `;`:
`D:\archive;\\nas\share\s2n`), which wins over `config.json` when it is set and not
empty. A folder is compared with the list once both are resolved: symbolic links and Windows
junctions followed, `..` taken out, on Windows without the letter case, `/` or `\`, and the
`\\?\` / `\\?\UNC\` prefixes (a share as `\\server\share\…`). A destination outside them
is refused when it is saved or tested, with the reason and the list; one already saved
that a change of the list (or a link that now leads elsewhere) puts outside fails its next
round with the same reason, and its files are never written there. An entry that is no
full path is left out, with a note in the log; a list with no entry left allows no folder.
The setting stays as it is when the web UI saves archive destinations and when a
configuration backup is restored.

- **Files:** one format for serial and network lines (text, CSV, JSON Lines, pcapng, raw
  archive) and one for CAN buses (candump, ASC, TRC, BLF, or the same ones), gzip (not for the
  raw archive), every line or chosen ones, at least one (*every line* takes a deleted line's
  history too; a chosen line that is deleted later stays chosen, marked in the form, until it
  is unticked there).
  A file is made in `data/history/.archive-tmp` and gzip-compressed while it is written; it
  holds at most 256 MB of the history as stored and 256 MB as written (an export cut there goes
  on in the next file). It may not take the data disk below the shared free-space floor and a
  working margin (32 MB, less on a small disk), with what the other destinations' files hold.
  That room lies within the floor the history keeps above the shared one, and the history
  counts the files being made as free: archiving goes on once the histories have filled the
  disk, and never makes the history delete records to make room; without the room the round
  fails and says how much is free. A BLF file holds at
  most 500 000 records (it is made whole before it is sent; the rest goes in the next file).
  Files are made and sent in the archive's own threads, never in the ones the History tab or
  the serial ports use.
- **When:** hourly (the default; a minute or two after the full hour), daily (after local
  midnight) or when a segment of a line closes. When such a time went by while ser2netweb was
  not running (a computer that is off at night), the round goes at the next start. Whatever the
  schedule, a line uploads **at once when what the destination has not got yet reaches half of
  the line's size**, and *Upload now* sends at once. When the backups are ticked, a change of
  `config.json` sends one at the next check.
- **No gap, no overlap:** a destination keeps, per line, the number of the last record it got
  and the identity of the line's history (`data/history/archive.json`), and each upload begins
  right after it, also after a restart. Before each try of a file its name, records and
  SHA-256 are noted there too: a round after a lost answer or a crash finds the file in place
  (exactly its size) and finishes it instead of sending it again; a server that does not tell
  the size gets the file again (a duplicate rather than a gap). A `manifest.json` that was
  damaged and written again is still the same history (its segments are), so nothing is sent
  twice. A history that begins again — a
  line's history deleted and turned on again, a mapping or CAN bus id that a restored
  configuration brings back, a lost history folder: its record numbers restart — is sent from
  its first record, and the next file says so ("history began again"). The raw archive is
  sent a segment at a time, once the segment is closed (so `ser2netweb history verify` checks
  each zip on its own): a quiet line's raw archive sends nothing until its segment closes
  (the destination shows *waiting for the segment to close*). Changing a destination's format goes on from the same record (raw
  after text sends the segment the change falls in whole).
- **Each line on its own:** a line that fails, whatever the reason (a folder the destination
  refuses, a full quota, a format whose package is missing), does not stop the others: the
  destination shows *some lines failed* (`state` `partial` in the REST API) with the line and why, and sends *archive_failing* for
  that line from its third failure in a row (then at most once a day while it goes on). The
  line then waits for its own back-off (30 s,
  1, 2, 5 … 30 minutes): it is not made again meanwhile, and once the wait is over a round of
  its own tries it again, whatever the schedule (the page says when; *Upload now* tries it at
  once). BLF needs `python-can`: without it the format is
  refused when the destination is saved. A read of the history that fails in a way that
  may go by (no file descriptor left, a file another program holds, a time-out) is not sent
  at all: the line fails that round, keeps its place and is tried again after its back-off;
  nothing is passed over. Records the line dropped while their file waited or was made (its
  oldest segment, for its size or a low disk) are said as missed (below), never claimed. Only
  a block whose bytes are wrong, read again to be sure, is passed over: the records before it
  go, its records are said in the next file (and its `.sha256`), counted in the status
  (`damaged`) and logged, and the archive goes on after it. Files are made one at a time (the
  disk room for one is taken when it is made, not while it waits), so making them never holds
  up the serial bridges; sending them runs in parallel.
- **A destination that can't be reached** (or where no line went) is tried again by a round of
  its own after 30 s, 1, 2, 5, 10, 20 and then every 30 minutes, whatever its schedule (a
  change tries it at the next check, and ends a round still under way with the settings of
  before, as switching the destination off does; the waits run on a clock that a clock set back
  or forward does not move; a pending retry survives a restart); from the third failure in a
  row it sends the notification *archive_failing*, then at most once a day while it goes on. A
  line whose oldest records are about to go (its oldest segment holds records a destination has
  not got, and the line is within two segments of its size or the data disk is near the
  history's floor, where the oldest segments of all lines go) sends *archive_behind* and
  uploads at once, whatever the schedule. Records a line dropped before they were sent are
  counted at the next check (the destination's status: *records were dropped before they were
  sent*; `ser2net_archive_missed_records_total`) and said with *archive_behind*, then in the
  next file (a `.sha256` line, and the first line of a text file) and written to the line's
  history as a gap record. The count, and up to which record it went, is kept in
  `data/history/archive-missed.json`: a restart neither counts nor says the same records again.
  The destination's warning stays, also over a restart, until an admin presses *Acknowledge*
  next to it (audited as `archive_missed_ack` with the number acknowledged; a later upload does
  not clear it, the records are still lost). The count stays in the status and the metric; the
  next drop shows the warning again, with its own number, and is said with *archive_behind* at
  once. What a server answered goes into the status and the notifications only classified
  (refused, no answer, an FTP reply code, an HTTP status, an S3 error code), never as the
  server's own text.
- **On the destination:** each file goes under a temporary name first (`.<name>.<token>.part`,
  on WebDAV `.<name>.<token>.tmp`, since Nextcloud refuses `.part`; the same for every try of
  that file from this node, renamed into place without replacing anything; S3 objects appear
  whole anyway), and a **`<file>.sha256`** next to it holds its SHA-256 in the form `sha256sum
  -c <file>.sha256` checks, then comment lines: the line, the records and times in the file,
  its format, the line's **chain head** at the upload (an independent copy of the audit log's
  `history_anchor`: `ser2netweb history verify --anchor "<the text after chain head:>"
  data/history/<line>` finds what was cut or changed in the line since) and what was not
  archived. A `.sha256` that did not go up (refused, or ser2netweb was stopped just then) is
  tried again at the next rounds; neither the other lines nor the backups wait for it.
  **ser2netweb never deletes or writes over a file there**: a name that is taken gets `-2`,
  `-3` …; keeping the destination's size in bounds is up to the destination (a lifecycle rule,
  a cleanup job). A temporary file a failed try left behind is written over by the next try of
  the same file; one whose name turned out to be taken is deleted (only this node's own
  temporary files, which their token marks, are ever deleted).
- **File names:** a template with the fields `{node}` (this node's name), `{host}`, `{line}`
  (the mapping's or bus's name), `{line_id}`, `{port}` (the serial port, `ttyUSB0`, or CAN
  channel), `{tcp}` (a mapping's TCP port), `{kind}` (`mapping` or `can`), `{date}`
  (`2026-12-13`), `{time}` (`095800`), `{start}` and `{end}` (the first and last record,
  `20261213-095800`), `{date:<strftime>}` (`{date:%Y/%m}` makes two folders), `{utc_date}`,
  `{utc_time}`, `{seq}` (the file's number for this destination and line, `000042`) and
  `{ext}` (`log`, `csv.gz`, `zip` …); free text, `/` for subfolders. A name always ends in its
  format's extension (`.{ext}` is added when the template does not end with it). Times are
  this node's local time (the `utc_*` fields for UTC). Characters that are not safe everywhere
  become `_` (also `..`, and Windows' reserved names); lengths are counted in UTF-8 bytes (a
  field's text at most 64, a folder's name 240, a file's 200: the middle of a longer name is
  cut out, its start, times and extension stay). The form shows what the name would be now.
  The default: `{node}/{line}/{date}/{line}_{port}_{start}_{end}.{ext}`.
- **Configuration backups:** a destination can also receive the configuration
  (`config.json` each time it changes, without the session key `secret_key`, as a downloaded
  backup leaves it out), **only encrypted**: set a **backup passphrase** first (at least 10
  characters). scrypt turns it into two keys of their own (HKDF): an X25519 key pair and an
  authentication key. ser2netweb keeps the **public key and the authentication key** and
  forgets the passphrase: each backup is encrypted to the public key (a new X25519 key for
  each, as `age` does) with an AES-256-GCM key that also comes from the authentication key,
  the whole header bound in, and goes to `{node}/config/{node}_config_<UTC date>_<UTC
  time>.json.enc` (with its `.sha256`, which names the keys but holds none). So neither this
  node nor a copy of its configuration (`config.json`, `backups/`, a downloaded backup) can
  decrypt one, and whoever reads the backups on a destination (each header shows the public
  key) can't make one that decrypts. **The passphrase alone decrypts a backup**: keep it
  somewhere safe, apart from the backups (a password manager, a sealed envelope); without it
  nobody, not ser2netweb either, can read one. Each backup's header names the node
  (`instance_id`), when it was made and its number (larger for each change of `config.json` the
  node backed up, never below the Unix time in seconds, so it never starts again), all
  authenticated, so an older backup put under a newer name is told apart:

  ```bash
  ser2netweb backup decrypt node-a_config_2026-12-13_095800.json.enc   # asks for the passphrase
  ser2netweb backup decrypt FILE.json.enc -o config.json --passphrase-file pass.txt
  # → config.json: …, backup #1797155880 of node 4157e0c2a1b9d3f0, made 2026-12-13T10:58:00+01:00
  #   (and a NOTE when a backup of the same node made later lies next to it)
  ```

  Changing the passphrase gives both keys anew and sends the configuration again under them
  (the backups sent before still open with the old passphrase); removing it stops the backups
  of every destination. A configuration backup goes whenever the destination can be reached,
  also when every line fails. Restoring a local backup (Settings → Configuration backups)
  never brings back the archive destinations or the backup passphrase, not even with the
  traffic-history settings ticked: they stay as they are.
- **Credentials** (passwords, private keys and their passphrases, S3 secret keys) are kept in
  `config.json` like the other secrets there, never shown in a page or answered by the REST API
  (`********` where one is set; a form or a PUT that leaves one blank keeps it), and never
  written to a log. **A stored secret goes only to the destination it was saved for:** when the
  kind, server, port, URL, account, folder, bucket, region, CA file, *I trust this network* or
  *Authenticate as the service account* changes — in the form, the REST API or a *Test
  connection* of the form — every stored secret has to be typed again. *Test connection*
  connects, signs in and checks the folder (it makes it when it is missing; it writes no
  file); at most 6 tests a minute for each admin. A confirmed SFTP host key that changes needs
  the secrets typed again too. Every change of a destination, every test, a confirmed host
  key, the passphrase, *Upload now* and *Acknowledge* are in the audit log (`archive_add`,
  `archive_change`, `archive_delete`, `archive_test`, `archive_host_key`,
  `archive_passphrase`, `archive_upload`, `archive_missed_ack`).
- **Metrics:** per destination `ser2net_archive_up`, `ser2net_archive_failures`,
  `ser2net_archive_last_success_timestamp_seconds`, `ser2net_archive_files_total`,
  `ser2net_archive_uploaded_bytes_total`, `ser2net_archive_missed_records_total`, and per
  destination and line `ser2net_archive_unsent_bytes` and `ser2net_archive_behind`.
- **REST API:** `/api/v1/history/archive` (feature `history-archive`): reading the
  destinations and their status with an admin token; changing, testing or running one is an
  admin's web session's only, no token does it. See [REST API](rest-api.md).

---

**Next:** [REST API](rest-api.md) · **Related:** [Traffic history](traffic-history.md) · [Configuration & state files](configuration.md)
