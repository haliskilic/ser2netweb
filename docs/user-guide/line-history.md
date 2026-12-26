---
title: "Traffic history of serial and network lines"
description: "What a serial or network mapping records in its traffic history (sessions, data, line events) and how a part of it is played back as a virtual device."
---

**🌐 [Türkçe](../tr/kilavuz/line-history.md) · [English](line-history.md)**

# Traffic history of serial and network lines

Every mapping keeps a traffic history (on by default, 100 MB per line, `data/history/`):
who talked on the line, when, and what went to the device and came back. This page says
what a serial or network line records and how a part of it is played back as a virtual
device; the History tab, the downloads, the size settings and the permissions are described
with the history itself, on [Traffic history](traffic-history.md).

## What is recorded

**Sessions.** Each party that talks on a line is a session with a number of its own (the
numbers go on across restarts); session 0 is the device side itself. A session records its
kind, its address (`ip:port`), the user, its role and whether it may write, and when it
closes why and how many bytes went each way (*in*: what it sent towards the device, *out*:
what it was sent). A party that connected while the line had no history yet (the history
turned on later, off and on again, a slow start) gets its session with its first recorded
bytes (or, for one that only watches, with the first it is shown), marked `resumed`: what
it sends is never recorded as session 0. The close of a resumed session has `resumed_at`:
its byte counts are those of the whole connection. A history turned on starts with its
`history-on` event.

| Kind | Who | User |
|---|---|---|
| `raw`, `telnet`, `rfc2217` | a TCP client of the mapping's port | — (`tls_subject`: a TLS client certificate) |
| `tls` | the same over TLS (`protocol` says which) | — (`tls_subject`) |
| `connect-out` | the link of a connect-out mapping to its target | — |
| `udp` | each sender of a UDP mapping (ends after 2 minutes without a datagram, or the peer timeout); at most 20 new senders a second get a session of their own, the datagrams of the others share one (`many senders`, their number counted) | — |
| `modbus-tcp` | a master of a Modbus gateway (Modbus/TCP, or RTU over TCP: `framing` `rtu`) | — |
| `mqtt`, `sparkplug` | the writes from MQTT (`<base_topic>/tx`, a point's `/set`) or Sparkplug B DCMDs | — (the broker's clients are the broker's to know) |
| `console` | the web console (may write: operators and admins) | the signed-in user |
| `web` | a hex view, or the mapping form's Modbus test read | the signed-in user |
| `job` | a console command, sequence or file transfer, or a bootloader environment job, while it runs (`job`: its id; what it sends, its BREAKs, what it got) | who started it (an account or a token) |

A session of a [device token](ai-assistants.md) (an AI assistant, a test rig; since 3.14.0) also
has `assistant`, the token's name, and the pages show it as *AI: name*; its `auth` is `token`, as
any other token's.

**Traffic.** What reaches the serial port is recorded as *to the device*, in the name of the
session that sent it; ser2netweb's own (the poll string, `openstr`, `closestr`, a Modbus
gateway's poll, a pulse's off-write, a safe value) is session 0. What the device sends is
*from the device*, session 0 (every client got it). A Modbus gateway's reply goes to one
requester: it is recorded in that session's name, with the unit id the master sent and its
transaction id, and so is its request; bytes no request waited for are marked *dropped*. A
serial-to-serial bridge records *A>B* and *B>A*. Recorded traffic is stored as it went,
passwords typed to a device included (no redaction). Each chunk keeps the time it was read
or written; the capture points hand the traffic to the history in batches (every 250 ms or
128 KB), which moves no timestamp. What was collected goes to the history it was collected
for, before anything done to it: a clear removes what was sent just before it, a new size
or turning the history off comes after that traffic. While a line's history is off nothing
of it is collected; a crash loses at most the last batch.

**Line events**, each with the user who caused it where there is one, and how that user
acts next to the name (`auth`: `local`, `ldap`, `oidc`, `anonymous`, `token`, `cluster`;
`via`: the node of a cluster call). An account is shown by its name, a REST API token as
`api-token:<name>`, a cluster node's user as `ali (via nodeA)` with `auth` `cluster`: an
account that is merely named so shows its own `auth`.

| Event | When |
|---|---|
| `port-open`, `port-close`, `port-error` | the serial port opened (device, settings), closed, could not be opened or went away (`lost`); a failed open is recorded once per error, not at every retry |
| `serial-setting` | an RFC 2217 client changed a setting or line (setting, value, what it was; `refused` when the port did not take it), in its session's name, or a job set DTR or RTS (a board's reset), in the job's, or a user or a REST call did (3.13.0; `action`: the line action's name); `serial-settings-restored` after the client left |
| `break` | a serial BREAK (a telnet client's, the web console's, a job's) |
| `mark` | a mark set by a user, a script or a CI job (3.13.0; `text`, and `mark`: its id): see [Marks](traffic-history.md#marks) |
| `kick`, `refused` | a client kicked to make room (in its session's name), a connection or datagram refused by the allow-list, at max connections or with the port not open: at most one a minute per address and reason and 20 a minute per line; how many were held back (`held`) and from how many addresses is recorded with the next one, or when the minute is over (`why`: `held back`, with `repeated` and `repeats`: the addresses that retried most), so senders that are not let in can't fill the history |
| `write-refused` | a write refused: from MQTT or Sparkplug B (read-only, invalid, too long, busy), a request a read-only Modbus gateway refused, the input of a client that may only listen; bytes or a BREAK discarded while a job holds the port (`why` `held`, `job`: its id, `source`, `bytes`), once per session and job: the totals are in the job's `hold-end` |
| `live-change`, `start`, `stop`, `restart` | a mapping or a CAN bus created, changed or deleted (live; also by a reload of config.json, a backup restore and a restore from the change history, and a mapping by an import: `via`, `version`; a changed CAN bus: `sections`), started, stopped, restarted; a save of the form with nothing changed records nothing |
| `save-default`, `revert` | a live change saved as default or put back |
| `capture-start`, `capture-end` | a timed capture began, was stopped or ran out |
| `replay-start`, `replay-client`, `replay-end` | a replay of the line (below) |
| `job-start`, `job-end` | a console command, sequence, file transfer or bootloader environment job began or ended, in its session (`job`, `job_kind`, `title`; the end: `state`, `reason`, `bytes_sent`, `discarded`, and for operators and admins `detail`, which never quotes the traffic: that is in the job's result) |
| `hold-start`, `hold-end` | a job took the port for itself or let it go; the end says what the other writers sent meanwhile and lost (`discarded`: bytes; `sources`: by whom, with bytes, BREAKs, setting changes, messages) |
| `content-match`, `content-rule-off` | a content alert's rule matched (since 3.6.1), at the time of the traffic it matched: `rule` (its name, else its pattern shortened), `rule_index` (from 0), `match` (`text`, `regex`, `hex`), `direction` (`from_device`, `to_device`; on a serial-to-serial bridge `from_device` is what port A sent); no excerpt, since viewers see line events. At most 10 per rule in 10 s of traffic; what a rule had more is recorded when its 10 s are over (`why`: `held back`, `held`), and at most 60 a minute per line (then one `held back` with `held` when the minute is over); a rule switched off (`reason`) — see [Content alerts](content-alerts.md) |

The events of a change of the configuration are written once config.json has the change: a
deletion or a save that fails records nothing. Saving a deletion as default records nothing
either (the mapping's line is closed by then; its live deletion was recorded). A clock step
of the system clock and the gaps (traffic that could not be recorded) are recorded by the
history itself. A deleted mapping keeps its history: it is listed as deleted, with its name,
until an admin deletes it. Changes of a device's modem lines (CTS, DSR, CD, RI) are not
recorded.

For other features, `ser2netweb/history/capture.py` has the helpers that record into a
line: `record_event(state, "m-<id>", what, user, **details)` (also `mapping_event`,
`bus_event`) and `Session(line_of(state, key), kind, peer, user, role)` with `to_device()`,
`received()` and `close(reason)`.

## Replay as a virtual device

A time range or one session of a mapping's history can be played back on a temporary TCP
port, where ser2netweb answers as the recorded device: to try a client program, a SCADA
configuration or a script without the device. **Nothing is sent to the serial port.**
Operators and admins start and stop replays; viewers see the list without the ports and
addresses (the port gives the recorded traffic to whoever may connect); at most 8 run at
once, and their indexes and what they keep in memory share 64 MB.

- **Timed:** each client that connects gets the device side as it was recorded, from the
  start: with the recorded gaps, faster or slower (*Speed*: 2 = twice as fast), or as fast
  as possible (*Speed* 0); with *Loop* again and again (a pass takes 0.1 s at least). The
  range is fixed when the replay starts. It is read from the history as it plays, once for
  all its clients and passes (up to 8 MB of it is kept; a longer range is read on by each
  client), and paced by what the client takes; records due within 10 ms of each other go
  out together. What the client sends is ignored; a client that closes its sending side
  (`nc -N`, `socat -u`) still gets the stream, and counts against the max connections while
  it does; one that got nothing for the idle time since it stopped sending is let go.
- **Request/response:** for polled protocols. What went to the device from one session, up
  to the device's answer, is a request (its chunks less than 50 ms apart, at most 4 KB),
  what came back before the next request or a second's silence the answer (at most 64 KB);
  a request the device did not answer is left out, never joined to the next one. When a
  client sends bytes that begin with a recorded request, the longest one there is answered
  with its recorded answer (when it was answered several times, the next answer each time,
  in the recorded order, round and round), then the next request in what it sent: two
  requests in one packet are both answered; bytes no request starts with are skipped; a
  request that no longer one begins with is answered at once, one that begins a longer
  request waits 0.2 s for the rest; a client that sends 1 MB that matches nothing is
  disconnected; a client that reads its answers more slowly than it asks gets them as fast
  as it reads. Matching takes the same short time for every byte a client sends, whatever
  was recorded. The requests are indexed when the replay starts, one replay at a time on a
  node (at most 32 MB of memory, each different answer kept once, 30 seconds and 64 MB of
  recorded traffic; a longer range indexes its first part and says so; a start given up
  stops its indexing). On
  a Modbus gateway's line the port speaks Modbus/TCP: each recorded request (the unit the
  master sent, the PDU) is paired with the reply that went to the same session and
  transaction; a request without one (an offline unit, a broadcast, a timeout) stays
  unanswered; a client's request gets the recorded reply under its own transaction id, a
  broadcast write its echo (as the gateway answers it), one never recorded exception
  0x0B.
- **The port.** An enabled mapping that listens itself (a TCP server, a UDP mapping without
  a fixed reply address): the replay listens like it (its bind address, IPv4 and IPv6 when
  it takes both, its allowed client IPs, a TCP server's TLS certificate). A mapping that
  does not (connect-out, a UDP mapping with a reply address, a serial-to-serial bridge, a
  disabled mapping) and a deleted mapping's history (kept until an admin deletes it):
  **127.0.0.1 only**. Either way an admin may give a bind address together with allowed
  client IPs instead (a TLS mapping's replay keeps its TLS). The replay closes when no
  client has been connected for the idle time (10 minutes by default), after its time limit
  (1 hour by default, 24 hours at most), when its mapping is deleted, enabled or disabled,
  or changes where it listens (address, allowed client IPs, TLS), when a mapping is set to
  its port, when the line's history is deleted, and when the history no longer has the start
  of what it plays (a smaller size, or the history going round): what it keeps in memory
  never outlives the history.
  *Port* 0 takes any free port; a port of the web UI, a port pool, a CAN bus's service,
  another mapping or another replay is refused.
- **Where:** the Replay box of a mapping's History tab (a session or the range shown can be
  replayed from there), and the REST API (feature `history-replay`, operator tokens to start
  and stop):
  - `POST /api/v1/history/m-<id>/replay`, body `{"from": …, "to": …, "session": 3,
    "mode": "timed", "speed": 1, "loop": false, "port": 0, "idle_s": 600, "max_s": 3600}`
    (all optional; times in RFC 3339 or epoch ns; `mode` `timed` or `reply`; an admin
    token may add `"bind"` and `"allowed"`): 201 the replay, with its `port` and
    `address`; 400 invalid, 403 `bind` without an admin token, 404 no such mapping, 409
    `busy`, `empty` (nothing to replay there), `port`;
  - `GET /api/v1/replays` (`?line=m-<id>`): the replays running and the last 50 ended (a
    viewer token gets no port or address); `GET /api/v1/replays/{id}`: one, with each
    client's progress; `POST /api/v1/replays/{id}/stop`: stop it.
- **Recorded:** `replay_start` (with the address), `replay_stop` (by the user) and
  `replay_end` (idle, time limit, the mapping deleted or changed, its port taken by a
  mapping, the part of the history it replays dropped, the history cleared or deleted) in
  the audit log;
  `replay-start`, `replay-client`, `replay-end` in the line's own history, without the port,
  its address or the clients' addresses (viewers read the history; the clients' addresses
  are in the app log).

---

**Next:** [Console commands and sequences](console.md) · **Related:** [Traffic history](traffic-history.md) · [Archive destinations](archives.md) · [Content alerts](content-alerts.md)
