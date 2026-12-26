---
title: "Console commands, sequences, XMODEM/YMODEM"
description: "Saved console commands and step-by-step sequences that run on the server on one mapping or many, with waits, checks, transcripts and XMODEM / YMODEM sending."
---

**🌐 [Türkçe](../tr/kilavuz/console.md) · [English](console.md)**

# Console commands and sequences

Next to a mapping's console (**Console**), the **Commands** panel keeps commands and
sequences that run **on the server**, not in the browser: closing the page doesn't stop a
sequence, and the REST API runs the same ones. Operators and admins see it on a console
that types to the device (a network mapping that is not read-only and not a Modbus gateway);
viewers can't write to a device, so they have no commands.

![A console's Commands panel: a saved command sent and the sequence "Set network address" run, its steps in the jobs](../screenshots/13-console-commands.png)

**Three lists**, kept in `config.json` (`console_library`; written at once, not a live
setting: a restart, *Back to default* or a reload never takes a command back):

| List | Who sees it | Who edits it |
|---|---|---|
| **Shared** | every operator and admin | admins |
| **This mapping** | every operator and admin | operators and admins |
| **Mine** | only that account, from any browser (and its personal access tokens) | that account |

Deleting an account deletes its own list; deleting a mapping (saved as default) deletes
its list; the dashboard's **Copy** of a mapping (its row's **More** menu) copies its list
to the copy (the shared and personal lists stay as they are) — unless the library would
then be over its 5 MB, when the mapping is copied without its commands and a warning says
so.

**A command** sends text (with a line ending: CR, LF, CR LF or none), hex bytes or a key —
Ctrl-A … Ctrl-Z, Esc, Enter, Tab, Backspace, Delete, Space or **BREAK** (a serial BREAK, with
its own length since 3.13.0) — at a click. With *Repeat every* it is sent every N seconds (0.1 to 86400) for as long as
chosen when it starts — 1 hour unless told otherwise, 24 hours at most, and optionally at
most a number of times; the job shows when it ends — or until its button is clicked again,
the job is stopped, the mapping stops, or a few seconds after its user's last console of
that mapping closed. A command writes like any client: it doesn't hold the port.

**A sequence** is a list of steps, with options:
- **send** text (each of its lines followed by the line ending), hex bytes or a key;
- **wait for** a text or a regular expression, within a timeout (*Wait timeout* by
  default); a wait looks at what the device sent after the last send or the last match;
- **verify**: a text or a regular expression must be in what the device sent since the last
  send, within the timeout (it may be what a wait matched already). At least the last
  128 KB of the output are looked through (a regular expression: the last 64 KB): for a text
  that comes before more than that, use a wait;
- **delay** N seconds;
- **DTR / RTS** (3.13.0): one of the mapping's [line actions](#dtr-rts-and-reset-patterns), or steps
  of its own;
- **Stop when the device sends**: texts or regular expressions (`re:` in front) that fail
  the run at the step running when one comes (`Unknown command`, `## Error`);
- **pacing**: a pause after each character and after each line, for a device that loses
  characters at full speed;
- **echo check**: before a line's ending goes out, the device must have echoed the line as
  sent; a wrong echo is erased with backspaces and the line sent once more, then the step
  fails (the command never ran);
- **parameters**: `{ipaddr}` in a send, a wait or a verify is asked for when the sequence
  runs (text, a whole number, an IPv4 or MAC address, hex digits or one of a list; an
  optional pattern the value must match; a default). A value can't hold control
  characters (so it can't add a second line), and in a regular expression it is matched
  literally. A text can still add a command to its own line (`1; setenv bootcmd …`): where
  that matters, or an [AI assistant](ai-lab.md) may run the sequence, use a list, another kind
  or a pattern, which the whole value has to match. *Preview* shows every step with the
  values filled in, as it will be sent. For the text `{ipaddr}` itself write `{{ipaddr}}`; every other brace, in a command too, is
  sent as it is typed (`{"cmd":{"led":1}}`), and `{{{ipaddr}}}` is the value in braces.
  Up to 3.12.0 every `{{` and `}}` was sent as one brace: a command or sequence saved then
  with doubled braces (`{{"led":1}}`, `\d{{2}}`) sends them doubled since 3.12.1. It is not
  changed; the log names such items at each start: write one brace where one is meant.

The editor has a row per step and per parameter, and the item's **JSON** (to copy it
elsewhere or to the REST API). A U-Boot example:

```json
{"kind": "sequence", "name": "Set the IP address", "echo": true,
 "errors": [{"text": "Unknown command"}, {"regex": "## Error.*"}],
 "params": [{"name": "ipaddr", "kind": "ipv4"}],
 "steps": [{"type": "wait", "text": "Hit any key to stop autoboot", "timeout_s": 30},
           {"type": "send", "key": "space"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "setenv ipaddr {ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "printenv ipaddr"},
           {"type": "verify", "text": "ipaddr={ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "saveenv"},
           {"type": "verify", "text": "OK", "timeout_s": 10}]}
```

An item is at most 1 MB (its JSON) and the three lists together at most 5 MB; more is
refused (413) with a message. A change that makes the library smaller is always saved (a
library over 5 MB, from a hand edit or a restored backup, can be cleaned up). With the
values of a run filled in, a step has at most 65536 characters, and the values add at most
1 MB to a sequence.

**Regular expressions** (waits, verifies, error patterns, parameter patterns) are compiled
and run in a separate worker process, never in ser2netweb's own: compiling one may take
250 ms and each match 100 ms of processor time, and a sequence's expressions are at most
64 KB together. When an item is saved, its expressions are tried on test texts and one that
is not valid or too slow (`(a+)+b`, `(\w+\s?)+=> $` …) is refused with a message; a preview
or a run refuses one that is not valid and a parameter value whose pattern takes too long,
and a wait, verify or error pattern that takes too long on the device's output fails its
step (*a regular expression was too slow on the device's output or is not valid*). If the
worker process ends or can't be started, the step fails with *regular expressions could not
be run*. As the device's output grows, a wait looks again from 8 KB before where it looked
last; when its time is up it looks once more over everything since it began, so a match
longer than 8 KB that came in pieces is found then, at the end of the timeout.

**While a sequence runs it alone writes to the device** (so does a file transfer). The
start pane lists who else may write now; meanwhile what TCP and UDP clients, web consoles
and the poll string send is discarded, an MQTT write (`<base topic>/tx`) is refused with
`error: … holds the serial port` on `…/tx/result`, a serial BREAK and an RFC 2217 change of
the line settings (baud rate, parity, flow control, DTR / RTS) are not applied (answered as
on a read-only mapping), a port pool hands its new clients to the other mappings, and a
command or sequence started meanwhile is refused (REST: 409 `busy` with the job's id). What
a client's leaving puts back on the line — an RFC 2217 client's settings (*restore on
disconnect*), a BREAK it left on — and the mapping's own close string (the last client left)
and open string (the port was reopened) wait until the job ends and its last bytes have
left the port, then go in the order they came (the close string only if no client came back
meanwhile), so the job keeps the line as it began with it; a job started right after waits
for that too. Everyone keeps receiving what
the device sends. The job's result counts what was discarded or refused by source. (A Modbus gateway, the only mapping with Sparkplug
writes, runs no sequences.)

**Jobs:** the panel shows the mapping's jobs with their state (queued, running, done,
failed, stopped, interrupted), the step running, each step's result (where and why one
failed: a timeout, a verify that found nothing, a wrong echo, an error text, the port not
open, the mapping stopping) and **Transcript**: what was sent and received, with times, as
a text file. A running job keeps its last 1 MB of transcript in memory; once it ended, its
result and transcript are written to `jobs/` in the data folder (gzip) and kept across
restarts: the last 500 jobs or 200 MB, whichever comes first, the oldest go first. A job
that was running when ser2netweb stopped (a crash, a power cut) is listed as
*interrupted* after the next start (its transcript is lost). A mapping that stops or
restarts ends its jobs; a repeating command also ends when whoever started it may no longer
write (the account deleted or made a viewer, its REST token deleted or expired, the personal
access token it was started with deleted, expired or switched off with all of them, open
access switched off). Transcripts and the values of parameters are kept as they are — nothing is
masked, a password typed by a sequence included — as in traces and the traffic history:
whoever may read them (operators and admins) sees them. The jobs list shows every job to
every operator, also the steps of a sequence from someone's personal list (the hex view
shows them what it sends anyway): a personal list keeps the definition to its account, not
what a run of it sends.

**Several mappings at once:** *Several mappings…* runs a saved sequence on the chosen
mappings at the same time (32 at a time, up to 256), each with its own values: type them
in the table, or paste or load a CSV (a header row with `mapping` — a mapping's id or name
— and the parameters, a row per mapping; UTF-8: save a spreadsheet's CSV as *CSV UTF-8*,
or Turkish letters in names come out wrong), which fills the table. Every row is checked
first; a wrong one refuses the whole run. The result has a line per mapping: done, or the
step it stopped at and why.

**Send a file:** *Send a file…* sends a file of up to 64 MB with **XMODEM** (128-byte
blocks, with the checksum or CRC-16 as the receiver asks), **XMODEM-1K** (1024-byte
blocks, CRC-16) or **YMODEM** (the file's name and size first; several files in one batch).
Start the receiver on the device first (U-Boot: `loadx`, `loady`; it then waits for the
file): the transfer waits 60 s for it. A block the receiver refuses or doesn't answer is
sent again (10 times at most) — only a NAK or no answer sends it again, any other byte (a
receiver's "C" that crossed the first block, line noise) is skipped, and when a block that
went twice is acknowledged the answer to its other copy (a start NAK that crossed it, an
acknowledgement that came just after the timeout) is waited for — the block's time on the
line plus 0.25 s — and dropped, so no answer is taken for the next block's (this assumes a
receiver that answers a block it already has at once, as U-Boot's `loadx` / `loady`, `rx` /
`rb` and common bootloaders do); the transfer is *done* only once the receiver acknowledged
every block and the end; **Stop** cancels it
(a run of CAN characters to the receiver), and so does a receiver that cancels. A line that loses bytes of
a binary file — XON/XOFF flow control, fewer than 8 data bits — is refused before the file
is uploaded. The progress shows in the job; the upload is deleted once sent (`transfers/`
in the data folder holds it meanwhile; one file goes straight there, the files of a YMODEM
batch pass through the system's temporary folder first).

**Audit log:** every run and transfer is recorded when it starts and when it ends, with
who, the mapping, the command or sequence, the values and the result (`console_run`,
`console_run_end`, `console_repeat`, `console_transfer`, `console_bulk`, `console_job_stop`,
`console_library_add` / `_update` / `_delete`; the REST API's with `api_` in front); the
mapping's log says when a job holds its port. Feature builders: `ser2netweb/sequences/`
documents the step engine, the jobs and the writer hold as a reusable API.

## Earlier output

Since 3.13.0 a console opens with what the device sent last, so a crash message or a login
prompt that came before is on the screen at once. It stands between two grey lines: *earlier
output*, with the times of its first and last byte, and *live from here*. The terminal
answers no query (`ESC [ c`) that is in the earlier output, and what that output switched on
(colours, the alternate screen, a hidden cursor) is put back before the live data.

*Earlier output in the console (KB)* in the mapping's form, under *Trace and console*
(`options.console_replay_kb` in the REST API), says how much is kept: 16 KB unless changed,
at most 256, `0` turns it off and the console opens empty as before. Limits:

- It is kept in memory from the moment the mapping starts, also while no console is open: a
  restart of the mapping or of ser2netweb, and a saved change of the mapping, begin it anew.
  For what is older, use the [traffic history](traffic-history.md).
- It holds only what the device sent. A device that echoes what is typed sends that too, so
  the next person who opens the console, a viewer included, sees the last commands; set it
  to `0` where that must not be.
- When more came than is kept, it begins at the next line, or for output without line ends at the
  next carriage return or escape sequence.
- Only the web console's text view shows it: network clients and the hex view get live data
  only, and a Modbus gateway keeps none. On a serial-to-serial bridge it holds what both
  ports sent, as that console shows live.

## An AI assistant on the line

![A console with an assistant at work: its name, why it works there and what it sent last, with Take over and Keep assistants off](../screenshots/19-console-assistant.png)

Since 3.14.0 a console (and a CAN bus's page) says above the terminal which AI assistant or test
rig works on the line with a [assistant token](ai-lab.md), why, and, for operators, what it
sent last. People come first:

- **Type, or act on the line in any other way** (a command, DTR / RTS, BREAK, a restart, a frame
  on the bus), and the line is yours: the assistant's reservation, its running jobs and whatever
  it is in the middle of end at once, what still waits for an answer is withdrawn, and no
  assistant acts there until a minute after your last action. A DTR / RTS pattern that is cut off
  leaves the lines as its last steps would, a BREAK is switched off, and bytes the port already
  has still go out before yours. What the terminal answers to the device by itself is not typing.
- **Take over** does the same without sending anything.
- **What you started runs to its end**: while a console job of yours, a CAN transmission, a flash
  through the bootloader or the like runs on the line, an assistant's action is refused, a restart
  above all, with what runs and who started it. Not even an approval lets it through.
- **Keep assistants off** closes the line to all of them for 1 hour, for 8 hours, or until someone
  lets them on again. A restart of ser2netweb changes nothing about it: the hours go on.

Whoever opens the web pages without signing in, where that is allowed, counts as a person too, also
from the assistant's own computer: [require a login](security.md) where a token asks first. A
call with a REST API token doesn't: on a serial line it is another client, and an assistant only
waits until 5 seconds after what a client wrote.

The page **Assistants** (operators and admins; its link is there once an assistant token exists)
shows all of it at a glance: the actions that wait for a person's answer with every byte of them,
the lines assistants have or are kept off, their last 200 actions and, apart from those, the last
100 that were refused, and **Pause all assistants**, which stops them at once and lasts until
someone lets them act again, also after a restart. On every page, the number beside the link in
the top bar says how many actions wait.

- *Allow once* is for that one action; *Allow for 15 minutes* covers everything of the kind the
  request names from that token on that line. An action of two kinds (a reset that also answers
  the boot prompt) is one request that says so.
- After a **No** the token can't ask on that line for a minute, after the third in a row for 10
  minutes. The page and the console say until when; **Ask again now** ends it, and so does *Let
  assistants on again*. Noes to requests that waited together count as one, and one from more than
  an hour ago doesn't count any more. No answer within 2 minutes means no too.
- A request can be answered once it has stood in its place for a second; until then its buttons
  are dimmed. So a double click, or a click meant for something else, never allows the next one.
  What has its answer stays there for a moment with who gave it, when, and what became of it: a
  part of it went out, say, or the line doesn't run after its restart. If somebody was faster than
  you, you see the same, with **Take over** beside it.
- An answer is for the device that is connected now: when the line's port, its serial settings,
  where it connects to on the network or the CAN bus's adapter or bit rate change, reservations,
  requests and permissions for it end.

The audit log keeps the answers as `assistant_approve` and `assistant_deny`, and a request that
nobody answered as `assistant_unanswered`.

## BREAK and SysRq

**Send BREAK** above an operator's console holds the serial line in the break condition, for
0.25 s unless the mapping's *BREAK length (ms)* says otherwise (3.13.0; 50 to 3000, under *Data
handling*; `options.break_ms`). The same length goes for a telnet client's BREAK and a
sequence's; an RFC 2217 client switches the condition on and off itself. The **▾** next to the
button has more:

- **Long BREAK**: 1 second.
- **Repeat every second**: until *Stop repeating*, a few seconds after your last console of the
  mapping closed, or 60 seconds at most. It runs on the server and shows under **Jobs**. This is
  for a device that only listens at one moment of its start, such as a Cisco router's ROM monitor
  (password recovery): start it, then switch the device on.
- **Linux SysRq**: a BREAK and right after it one key, alone on the port, so that nothing else
  typed is taken for the key. `s` writes the disks, `u` makes them read-only, `b` restarts at once:
  sent in that order they restart a hung server with the least damage. `u`, `b`, `c`, `e`,
  `i` and `o` ask first.

SysRq works when the server's kernel has this serial port as its console (`console=ttyS0,115200`)
and allows the key: `sysctl kernel.sysrq` is a sum of the allowed groups, `1` allows all of them,
and many distributions allow only a few (`echo 1 > /proc/sys/kernel/sysrq`, or `kernel.sysrq = 1`
under `/etc/sysctl.d/`). The answer, `sysrq: HELP : …`, comes on the console. Limits:

- Not on a read-only mapping, a Modbus gateway or a serial-to-serial bridge, nor while a job holds
  the port.
- Some equipment halts on a BREAK (Sun and older Cisco), and a device sends nothing itself while
  one lasts.
- Some USB adapters can't send a BREAK (the console says so) or send one of a fixed length (that
  is not noticed).

The audit log has each of them as `mapping_break`, with the length or the SysRq key, and the
line's history the BREAK with its length. The REST API sends them too
([REST API](rest-api.md)).

## DTR, RTS and reset patterns

Since 3.13.0 the **DTR / RTS** menu above an operator's console shows how the two output lines
of the serial port stand and switches them, and plays the mapping's named **line actions**, such
as a board's reset. Many boards reset when these lines change: an action asks first unless its
*Ask before it is played in the console* is off.

The actions are in the mapping's form, *Data handling → DTR / RTS actions* (at most 16;
`options.line_actions` in the REST API). Each has a name and its steps, separated by commas:

- `dtr on`, `dtr off`, `rts on`, `rts off`, `break on`, `break off`, and times such as `100 ms`;
- what stands before a time is switched together (on Linux and macOS DTR and RTS in one go) and
  held that long: `dtr off, rts on, 100 ms, rts off`;
- at most 32 steps and 10 seconds; a `break on` has to be ended with `break off`.

*on* is the line asserted. At the pin of most TTL adapters that is the **low** level: with RTS
wired to a reset input, `rts on` holds the board in reset. The form has examples to start from;
check them against your board's wiring:

| Example | For |
|---|---|
| ESP32 reset, ESP32 bootloader | boards with the usual two-transistor circuit (RTS to EN, DTR to IO0) |
| Arduino reset | boards that reset through a capacitor on DTR |
| STM32 BOOT0 | an adapter with DTR on NRST and RTS on BOOT0 (others wire them the other way round: check your board's wiring) |

A sequence plays an action by its name or steps of its own
(its *DTR / RTS* step), and the REST API does the same and can answer what the device sent after
it ([REST API](rest-api.md)). Limits:

- However a pattern ends (a stop, an error), the lines are left as its last steps leave them.
- It is refused on a read-only mapping, a Modbus gateway and a serial-to-serial bridge, while a
  job holds the port, for a line the port drives itself (RTS with RTS/CTS flow control or
  RS-485, DTR with DSR/DTR), and while an RFC 2217 client is connected, which sets the lines
  itself. A virtual port (a pseudo-terminal) has no such lines.
- The times are right to a few milliseconds, more on a busy machine: from about 10 ms on.
- The lines keep their state until something changes them or the port is opened again. With
  *Open the serial port only while a client is connected* that is soon: the port closes after the
  last client.
- Every change is in the audit log (`mapping_lines`) and in the [line's
  history](line-history.md) as `serial-setting`, with the action's name.

---

**Next:** [Change history](change-history.md) · **Related:** [Usage](usage.md) · [Bootloader environment](bootloader.md) · [REST API](rest-api.md) · [Use case: console server](../use-cases/console-server.md)
