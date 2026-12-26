---
title: "Traffic history: History tab, downloads, sizes"
description: "Each mapping and CAN bus keeps a circular, hash-chained history of who connected and what was sent: the History tab, downloads, permissions, sizes, other nodes."
---

**🌐 [Türkçe](../tr/kilavuz/traffic-history.md) · [English](traffic-history.md)**

# Traffic history

Every mapping and CAN bus keeps a traffic history; this page covers the History tab, the downloads, who sees what, the sizes, the REST API and the command line, and other nodes.

Every mapping and CAN bus (each **line**) keeps a **traffic history**: who connected, when and
from where, what was sent to the device and what came back, and what happened on the line
(the port opened or failed, a setting changed and by whom, a client refused or kicked, a live
change, a start or stop), kept back in time in a circular store of a size per line: when a
line's history is full, its oldest records go first. It is on for every line, the existing
ones too after the upgrade (100 MB each by default), and it runs next to the trace files,
timed captures and CAN recordings, which stay as they are.

- **What it records:** each **session** (one party talking on the line: a TCP client, a
  telnet / RFC 2217 / TLS client, a web console, a REST API send, a Modbus TCP master, a
  connect-out link, an MQTT / Sparkplug write, a cluster node, a CAN client) with its kind,
  address, user or token name, role, TLS client certificate and whether it may write, and
  when it ended, why and how much it moved; the **data** with ns time stamps and its
  direction (to the device with the session that sent it, from the device to every client
  or, as the Modbus gateway's replies, to one); every **CAN frame** received, and each one
  sent with its session and result; **line events**; **gaps** (traffic that could not be
  recorded, and why) and steps of the system clock (on Linux also one made while
  ser2netweb was stopped, found at the next start within the same boot). Session numbers
  go on across restarts; session #0 is the device side.
- **On disk:** `data/history/<line>/` (`m-<mapping id>`, `c-<bus id>`): segments of 4 MB of
  independently compressed blocks with a time index, and `manifest.json`. Writing never holds
  up the traffic: it is queued, and what does not fit (a disk far too slow) becomes a gap
  record. The history keeps a free-space floor of its own above the data disk's shared one
  (where traces and CAN recordings pause): the shared floor plus 2 % of the disk (at least
  64 MB, at most 288 MB, never more than an eighth of the disk), so traces, CAN recordings
  and the archive destinations' files keep their room once the histories have filled the
  disk. Below it the oldest segments of all lines are deleted first to make room, a line's
  newest one kept (also that of a line deleted live, until the deletion is saved); all.log
  says the first deletion and then at most one line a minute. A disk another program filled
  is handled the same way: the history deletes its own oldest segments rather than write
  into the shared floor, and a line pauses (a gap record says how much is missing) only when
  nothing of the history is left to delete, or when deleting frees nothing. Some file systems
  (btrfs, ZFS) show the space of a deleted file only seconds later: it counts as free
  meanwhile, so no more is deleted than is needed. Where it has not shown after a minute
  (file-system snapshots still hold the files), no more segments are deleted, all.log says
  so, and the lines go on once the disk has more free space; one more segment is tried every
  hour.
- **Hash chain:** each segment carries a SHA-256 chain value over the one before it, and
  every hour each line's chain head goes into `data/history/anchors.log`, whose lines are a
  hash chain of their own; the audit log keeps the hash of its newest line
  (`history_anchors`). A check
  (**Verify** on the History tab, daily by itself, `GET /api/v1/history/<line>/verify`,
  `ser2netweb history verify`) finds a segment changed, put in or removed, also in the
  middle and also the newest ones: the tab shows **verified** or **broken at segment N**
  (notification *history_broken*). It does not protect against someone who can rewrite the
  data folder and the audit log alike (root).
- **A deleted mapping or bus** keeps its history (it is listed under *Settings → Traffic
  history → Deleted lines* with its name of the time) until an admin deletes it there.

## The History tab

**History** on a mapping's row in the dashboard (the panel's **Traffic history** tab, next
to the mapping's **Log** and **Trace files**; *Open on a page of its own* gives
`/history/<line>`, whose **← All history** goes back to every line's history) and the
**History** tab of a CAN bus's page (its log is the page's **Log** tab):

![A Modbus gateway's History tab: its events with the Modbus fields decoded, and the replay as a virtual device](../screenshots/08-history.png)

- **The header:** size used of its limit, coverage ("last 2 d 6 h": from its oldest to its
  newest record), the hash chain's state with **Verify**, whether it records (or why not), and
  **Download**. When the size covers less than an hour at the rate written so far (a busy
  CAN bus), a hint says how long it covers, with the size form for admins.
- **Sessions:** number, kind, who (account or token), address, opened, closed, duration, bytes
  (frames) in and out, close reason. A click shows that session's events. The list is made
  from what can be read: while a segment can't be opened, a session that began and ended in it
  is missing, and one that only ended in it may show as open (the events show a gap there,
  and downloading the list breaks off). Next to a user's
  name, in the sessions and in the events, is how it acted: *[local account]*, *[LDAP]*,
  *[Single sign-on (OIDC)]*, *[no sign-in]*, *[API token]* or *[cluster node, via hub]* (a
  call another node passed on): an account whose name only reads like another (`ali (via hub)`,
  a token's name) is told apart.
- **Events:** time in ms (this browser's time zone, or UTC), session, direction (▶ to the
  device, ◀ from it; A → B / B → A for a serial↔serial bridge), length and content as hex,
  text (in the mapping's console encoding) or both. Session openings, line events and gaps
  stand out. Filters: a time range, *Jump to* a time, a session, a direction, the kind of
  event (traffic, sessions, line events and gaps), a text or hex search in the traffic, a CAN
  id with a mask. Pages of 500 (**Newest**, **Older**, **Newer**); **Follow** shows new events
  as they come, a second after they were written at most (on a line that brings more than a
  page between two looks, it jumps to the newest events and says about how many it left
  out). A page reads for at most 3 seconds: *Search on* goes further. A newer page of yours
  on the same line ends your older one that still runs. Text that could start a line or turn
  it around (control characters, line separators, bidi controls) shows as `·`.
- **Modbus:** a Modbus gateway's frames are shown decoded under their bytes (unit, function,
  address, count, values, an exception and its name, a wrong CRC, the transaction of a
  Modbus/TCP frame) with each request paired with its response and the response time; for
  another mapping that carries Modbus RTU, tick **Decode Modbus** (the master must be on the
  network side: what goes to the device is read as requests; a serial↔serial bridge is not
  decoded). Display only: the history keeps the bytes as they are.
- **Admins** also find the line's size (the default, a size of its own, or off) and **Delete
  this history** on the tab.
- **Replay:** with the replay of the history there (a mapping: *Replay as a virtual device*;
  a CAN bus: *Replay from the traffic history*, operators), each session row has **Replay…**
  and the Events view **Replay this range…** (the events shown), which fill the replay in.

## Marks

A mark names a moment of a line (3.13.0): *test 12 begins*, *power switched off*. **Mark…** above
a console and in the History tab (operators, a mapping's or a CAN bus's line) asks for the text
and sets it now; the Events view shows it with your name, and its **Show from here** and **to
here** put its time into the filters, which a download takes over too. A script or a CI job sets
marks over the REST API and needs no clock of its own to fetch exactly what came between two:

```bash
H="Authorization: Bearer $TOKEN"; URL="http://HOST:8080/api/v1/history/m-<mapping id>"
curl -X POST -H "$H" -d "{\"text\":\"run $RUN begins\",\"id\":\"run-$RUN-start\"}" "$URL/marks"
./run-tests.sh
curl -X POST -H "$H" -d "{\"text\":\"run $RUN ends\",\"id\":\"run-$RUN-end\"}" "$URL/marks"
curl -H "$H" -o "run-$RUN.log" "$URL/export?format=text&from=mark:run-$RUN-start&to=mark:run-$RUN-end"
```

Wherever a call takes `from` and `to` (events, sessions, marks, downloads, a mapping's replay, and
`ser2netweb history export --from --to`), `mark:<id>` stands for the newest mark with that id and
`no:<number>` for the record with that number. Limits:

- A mark is a record like the others: part of the hash chain, of every download and of the
  archives. It can't be changed or removed, so write no personal data into it. Viewers see marks.
- A text has 1 to 200 characters; an id 1 to 64 letters, digits, `.`, `_` or `-`. Give each run its
  own id: one used again means its newest mark.
- At most 60 marks a minute on a line. A line whose history is off takes none (`409`), so a script
  notices.
- A mark goes when the size limit drops the records around it. A mark that is not among the
  records a call can search in 3 seconds is not found by its id: use its number.
- Marks are set on the node that has the line, not through another node.

## Downloads

**Download** takes the Events view's time range and filters (gzip optional):

| Format | For |
|---|---|
| Text (`.log`) | the trace format with ms, the UTC offset, the session and its address: `2026-12-12 19:52:07.123+03:00 #3 10.0.0.5:51234 net>ser [8] 01 03 ...`; sessions, line events and gaps on lines of their own, Modbus decoded after ` \| ` |
| CSV | a row per event: UTC time, epoch ns, record, type, session, its kind, user and address, direction, length, CAN id (as candump writes it: `123`, `18FF50E5x`) and its flags (FD, BRS, ESI, RTR, ERR), hex, text, details. UTF-8 with a BOM, so a spreadsheet reads it as UTF-8. A text cell that begins with `=`, `+`, `-`, `@` (also their full-width forms), a tab or a CR, also after blanks or zero-width characters, gets a `'` in front, also after a `;` within the cell (where a spreadsheet with Turkish or German regional settings splits the line), so that no spreadsheet runs a device's or a client's bytes as a formula; the hex column keeps the exact bytes |
| JSON Lines | every field, one object a line (scripts, a SIEM); line separators, bidi and other control characters written as `\uXXXX`, as in the text format, so that every record is one line |
| pcapng | Wireshark: one interface for the line, a packet per data record with its direction and ns time stamp, the session and the line's events in packet comments (what came after the last one on a packet without data at the end); a CAN bus as SocketCAN frames, a mapping's bytes as raw payload (`LINKTYPE_USER0`) |
| candump, ASC, TRC, BLF | a CAN bus's frames for can-utils, Vector and PEAK tools (sessions and events as comments where the format has them; BLF needs python-can). A frame of a client that was refused, expired or failed is in the text formats with its result in the comment before it; a BLF file, which has no comments, leaves it out. A BLF file is made whole on the data disk before its first byte goes out: at most 500 000 records (take candump or ASC for more), and not when the disk is almost full |
| Raw archive (`.zip`) | the segments and `manifest.json` as stored: `ser2netweb history verify <zip>` checks it offline, `ser2netweb history export <zip>` converts it |
| Sessions (CSV, JSON) | the session list only, without the traffic (of the filters the time range and the session apply), in the order the sessions ended (those still open last) |

Every download is recorded in the audit log (`history_export`, `api_history_export`: who, the
line, the format, the range, the filters). A download that can't be read to its end (a block
that is damaged, a segment that can't be opened or that the limit deleted meanwhile) breaks
off: the browser or client reports an incomplete download, never a whole one, and all.log
says `broken off`; `ser2netweb history export` exits with 2 and deletes the file it had begun.

Reading the history never holds up the bridges: pages, chain checks and downloads run in
threads of their own, at most 2 reads (pages, chain checks) and 2 downloads per user at a
time and 8 and 4 for everybody, one of those 4 kept for operators and admins; a viewer's
session-list downloads have places of their own (1 per viewer, 2 for all viewers), so they
never hold an operator's; all the calls of one History: read token together have at
most 4 reads and 2 downloads. A download holds its place until the client has it all: one
whose client takes less than 1 KB/s for a minute is broken off (the web server itself cuts
a client off that takes nothing for about 10 seconds: over a very slow link take a narrower
range or gzip). A call over the limits waits up to 3 seconds and then answers `429`; the
History tab then says so and stays as it is (it asks before it downloads), as it does for a
download refused for another reason. An events page holds and answers about 8 MB at most
(then it ends early, with `next`). Reading never cuts the block a line is collecting short (a client that polls must
not make the history cover less time); a download writes it first at most once in 5
seconds per line, so a file reaches to the last few seconds.

All the history's heavy work shares one CPU budget (since 3.6.1): pages, searches,
downloads, chain checks, archive files, other nodes' calls and replays. Where Python has
its global lock (the GIL, every usual build) one of them works at a time. Every call
running gets an equal share of its time (four downloads four shares, one replay one), no
kind of work is starved, and each gives way while the event loop that runs the bridges and
the web UI is late. An archive file for a destination whose line is about to drop records it
has not got (the state behind `archive_behind`) goes before all of them: losing records
weighs more than a fast download. In the tests, a combined load of exports, searches,
archive rounds, cluster reads and
a replay next to 12 recording lines kept `/healthz` at about 60 ms (median) instead of
0.3–0.4 s, and the bridges kept up. Bulk work still shares the processor with the bridges: on a
small board, large downloads take longer while the lines are busy.

## Who sees what

| | viewer | operator | admin |
|---|---|---|---|
| Sessions, line events, size, coverage, chain state | yes | yes | yes |
| The traffic itself (bytes, frames, Modbus fields) and searching it | – | yes | yes |
| Downloading the session list | yes | yes | yes |
| Downloading with the traffic (every other format, the raw archive) | – | yes | yes |
| Sizes, the default, on / off | – | – | yes |
| Deleting a line's history, or a deleted line's | – | – | yes |

A viewer's Events view shows how much went which way, never what. (A console opens with the
device's last output for viewers too, as they see it live; what was sent to the device is not
in it: [Earlier output](console.md#earlier-output).) API tokens follow their
role (viewer, operator); **no token changes sizes or deletes** (an admin's token neither: an
admin does it in the web UI). A token with the scope **History: read** (*Settings → REST API
token → More tokens*) reads every line's history, its traffic and downloads included, and
nothing else (also `GET /api/v1/info`): for a collector or a SIEM.

## Sizes and settings

*Settings → Traffic history* (admins): the size every line keeps (`history.default_mb`, 1 to
100000 MB, 100 by default), each line's own size or *off* (what it has stays readable), the
deleted lines' histories, and the disk: what the histories take, what their sizes add up to,
and a warning when that is more than the disk has room for (above the history's own floor,
*On disk* above). A line's setting is also on its
History tab. Sizes are not in the mapping form or the mapping REST calls: an operator who
changes a mapping can't turn its history off or make it smaller. Every change is written to
`config.json` at once (not a live change), recorded in the line's history and in the audit
log (`history_default`, `history_line`, `history_clear`, `history_delete`); lowering a size
deletes the oldest records at once.

![Settings → Traffic history: the default size, each line's size, what the histories take against the disk](../screenshots/09-settings-history.png)

How long 100 MB lasts (measured; data that compresses lasts longer):

| Traffic on the line | On disk | 100 MB keeps about |
|---|---|---|
| A GPS receiver: 2 NMEA sentences a second | 120 B/s | 10 days |
| Modbus RTU: 10 polls a second | 230–300 B/s | 4–5 days |
| CAN: 1000 frames a second (about 35 % of 500 kbit/s) | 3.5 KB/s | 8 hours |
| 115200 baud, half loaded both ways, data that does not compress | 12 KB/s | 2 hours |
| A line nobody uses | sessions and events only | months |

After the upgrade an admin sees a notice once on the dashboard: history recording is on, and
how much its sizes reserve on this node's disk, with a link to *Settings → Traffic history*.

## REST API and the command line

`/api/v1/history` (API 1.10.0, feature `traffic-history`): the lines; `.../<line>/sessions`,
`.../events` (the filters `from`, `to`, `session`, `dir`, `type`, `q`, `qhex`, `can_id`,
`can_mask`, `cursor`, `limit`, `order`, and `text=1`, `modbus=1`), `.../export?format=...`,
`.../verify`, `.../marks` ([Marks](#marks)). Times are RFC 3339 or epoch ns, a mark or a record
number. Details: [REST API](rest-api.md) and
`openapi.json`.

```bash
# the last hour of a mapping's traffic as text, Modbus decoded
curl -H "Authorization: Bearer $TOKEN" -o plc.log \
  "http://HOST:8080/api/v1/history/m-<mapping id>/export?format=text&modbus=1&from=2026-12-12T18:00:00Z"
# check a downloaded raw archive offline, and turn it into a pcapng for Wireshark
ser2netweb history verify plc.zip
ser2netweb history export plc.zip --format pcapng -o plc.pcapng
```

`ser2netweb history verify <folder | data/history | zip> [--anchor TEXT] [--json]` checks
one line, every line or an archive (with `--anchor`, against a chain head from the audit
log; `--json` prints the result as JSON; exit status 0 intact, 1 broken, 2 unreadable or no
traffic history); `ser2netweb history export <folder | zip> --format FMT [--from --to
--session --dir --type --text --hex --can-id --can-mask --modbus --content hex|text|both
--encoding ENC --utc --gzip -o FILE]` writes any download format (`--content` and
`--encoding`: the bytes of the text format as hex, text or both, and the text's encoding, as
a mapping's console has it). A file that `-o` names is replaced once the new one is whole,
and stays as it was when the export fails (the new one is made in the same folder, which
must be writable); the history that is read can't be the output.

## Other nodes and All history

Each node keeps its own lines' history; any node shows the others' too, read through it:

![All history: the lines of this node and of a LAN cluster node](../screenshots/10-history-overview.png)

- **LAN cluster** (while the cluster is on): **History** on a cluster node's mapping in the
  cluster panel opens that line's History tab (`/history/nodes/<node ID>/<line>`), with its
  sessions, events, Verify and downloads. They are asked from the node that owns the line
  with signed cluster requests (never the raw key of 2.8) that name the user acting here and
  their role; **that node applies its own rules to them** — a viewer gets no traffic there
  either — and records a download in its audit log as `cluster-peer:<this node>/<user>`.
  Mind the link: cluster nodes that serve plain HTTP carry the traffic of another node's line
  (typed passwords included) across the network in clear, as they carry the mappings'
  settings already — turn on *Admin TLS* on the cluster's nodes where that matters.
- **Remote nodes** of [Fleet updates](fleet-updates.md#fleet-updates) (added by address and token): their
  history is read with the token this node keeps for them, over the certificate confirmed
  for them (plain HTTP only with *I trust this network*), and **only when that token has
  the scope History: read** there (tick it in the add dialog when the node makes the token,
  or add it to the token on that node later, in place: *Settings → REST API token →
  Scopes…*). A token without scopes — a viewer, operator or admin token pasted for 3.5's
  *Fleet updates* — reads none of it: All history says the token can't read the history
  (give it the scope there, or re-enrol the node). Each request names the user acting here
  (`X-Ser2net-Acting-User: <this node>/<user>`): that node writes it into its audit log with
  a download, marked as a claim (`claimed by the calling node: "…"`; the token is what it
  checks, and only a History: read token's claim is written), and gives each such user
  their own places among its reads and downloads and their own running searches - all the
  calls of one token together, claimed or not, the token's places (4 reads, 2 downloads: the
  name is a claim), and the download place that node keeps for its operators and admins
  stays theirs.
- **This node applies its user's role too**: a viewer here sees no traffic of another node
  (no bytes, no search in them, only the session lists to download), even where the token
  could read it; operators and admins (and a token with History: read here) see it as there.
  Sizes and deletion are changed on the node itself. An open-access visitor (no login) sees
  this node's history only. The other nodes' addresses, versions and errors (the inventory
  the *Fleet updates* page shows admins: a changed certificate, a refused connection, what
  the token may do there) are for admins here too, in every answer: others see their names,
  their state and a plain reason.
- **Downloads pass through as they come**, never held whole here: from a cluster node as a
  stream whose every piece is signed and checked before it is passed on (an altered piece
  never is), from a remote node over its pinned TLS, framed the same way with keep-alives
  (a filtered download that finds nothing for minutes goes on). A download that breaks on the
  way — altered, cut off, the owning node failing half-way — ends broken (the browser shows
  it failed), never as a complete file. At most 8 run through a node at a time, 3 of them for
  one user or token (then `429`); chain checks of other nodes' lines share these places. Both
  nodes' audit logs have it (`history_export` here names the node).
- **Reading a cluster node's line** (its sessions and events) has 2 places per user or token
  at a time; all requests to cluster nodes for their history together have 6, so they don't
  hold up the rest of the cluster. A read that finds no place within a few seconds answers
  `429`: try again in a moment.
- **A node before 3.6.0** has no history to read: its line's page and All history say
  *History needs 3.6 on <node>* (REST: `501 old_node`).

**All history** in the top bar (`/history`; the *History* link and the *History overview*
page before 3.8.0) is every line of every node
— this one, the cluster's and the remote nodes — with its node, kind, size used of its limit,
coverage, hash chain state and its **last archive** (the last upload to an [archive
destination](archives.md), where there is one; blank otherwise); deleted lines are
marked, and a node that can't be read is named with the reason. A line opens its History
tab. **Search the sessions** finds sessions on every node by address, user, kind and time
range — who talked on which line, from where and when, never the traffic itself — newest
first, each linked to its line.

## Metrics and notifications

`/metrics` has per line `ser2net_history_bytes`, `ser2net_history_limit_bytes`,
`ser2net_history_coverage_seconds`, `ser2net_history_recording`, `ser2net_history_paused`,
`ser2net_history_chain_ok` (once checked), and since the start
`ser2net_history_written_bytes_total`, `ser2net_history_gaps_total` and
`ser2net_history_dropped_total{unit="bytes|frames|records"}`. The notifications
*history_paused* (a line's history can't be written), *history_gap* (traffic it could not
record) and *history_broken* (its hash chain) are off until ticked in *Settings →
Notifications* (under *Traffic history and archive*).

**Personal data:** the history holds user names, client addresses and, for operators and
admins to see, the traffic as it was, passwords typed to a device included (nothing is
redacted). See [PRIVACY.md](../PRIVACY.md); turn it off for a line, or make it smaller, where
that is too much.

---

**Next:** [Archive destinations](archives.md) · **Related:** [Traffic history of serial and network lines](line-history.md) · [REST API](rest-api.md)
