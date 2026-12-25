---
title: "Content alerts: watch traffic for text or bytes"
description: "A mapping watches its own traffic for a text, a regular expression or hex bytes; a match is logged, sent as a notification and kept in the traffic history."
---

**🌐 [Türkçe](../tr/kilavuz/content-alerts.md) · [English](content-alerts.md)**

# Content alerts

A mapping can watch its own traffic for a text, a regular expression or hex bytes: the
mapping form's **Content alerts**, in its **Alarms** section (up to 20 rules; the REST API's
`options.content_rules`). A match is written to the mapping's log (and `all.log`) and sent
as the notification **Traffic content matched** (`content_match`) with a short excerpt,
when that event is ticked in Settings → *Notifications* (under *Serial lines*). Since
3.6.1 each match is also a `content-match` event in the
line's traffic history, at the time of the traffic it matched (the rule and the direction, no
excerpt: at most 10 per rule in 10 s; see the line events in [Traffic history of serial
and network lines](line-history.md)). CAN buses have their own alerts ([CAN buses](can.md)).

- **A rule:** a name (blank: the notification names it by its pattern), the match type —
  **Text** (the text as it is, letter case counts), **Regular expression** (Python syntax;
  `(?i)` at the start ignores letter case) or **Hex bytes** (`02 FF 10`, `02:ff:10`,
  `0x02 0xFF`, `02ff10`; up to 64 bytes) —, where to look (**What the device sends**, **What
  is sent to the device** — by a client, the web console, MQTT, the poll string or the
  mapping's open and close strings — or **Both directions**; on a serial-to-serial bridge
  the device is port A: what port A sends, what port B sends), **Notify at most every** so
  many seconds (1–86400, 60 by default) and an **On** box. A text or regular expression has
  at most 256 characters (a hex pattern at most 320).
- **How it matches:** text and regular expressions are matched in the traffic decoded with
  the mapping's *Console text encoding* (bytes it can't decode read as `�`), line by line: a
  CR or an LF ends a line, so `^` and `$` are a line's start and end, and no match spans
  two lines. A line is searched once it is complete: when its line end comes. What the
  device sends is also searched when it gets no new traffic for a second (a prompt without a
  line end, such as `login:`, is found that way); what is sent to the device when it gets
  none for 5 seconds (past a pause in typing, so a typed command is searched on Enter, but a
  command sent without a line end, by MQTT or a poll string, is found too; on a
  serial-to-serial bridge both ports are devices and get the 1-second look). The pauses are
  measured on the monotonic clock: a step of the system clock changes nothing. A typed
  command is best caught with a rule for *What is sent to the device*: the device's echo is
  what the device sends, and a *Both directions* rule may see it at a pause in typing. A
  line is never searched while it is
  still arriving, so `OK$` does not match the `status OK` of `status OK, but degraded` and
  `TEMP=(\d+)` reports `TEMP=123`, not `TEMP=1`. A device's line that pauses for more than a
  second in the middle is searched at the pause: a match that reaches the pause is counted
  then (its excerpt shows the line up to the pause) and not again when the line goes on;
  each occurrence is counted once. A line that grows past 4096 characters is searched in
  parts as it arrives. A regular expression reads at most 1024 characters per search: a
  longer line is searched in windows of 1024 characters, 512 apart, each seeing a few
  characters of the line around it (so `\b` and a lookbehind work at a window's edge), and
  a match of up to 512 characters is found anywhere in it. One that runs on (`ERROR.*`) is
  found where it begins and counted once, as far as it goes; `$` and what else needs the
  line's end are sure in lines of up to 4096 characters. Hex bytes are matched in the raw
  bytes, each occurrence once. A pattern that arrives split over several reads is found all
  the same. The matching runs in a thread of its own and reads what came at most ten times a
  second; text and hex rules search each batch with the C code of Python's string search (in
  proportion to the traffic, for a pattern of bounded length), so the thread leaves the rest
  of ser2netweb its share of the processor (in the tests, 20 text rules over a 1 MB backlog
  kept the event loop's network round trips within about 1.5 times their usual time). If it
  can't keep up (more than 1 MB waiting for a mapping), the rest is left out, the mapping's
  log says how many bytes were not looked at, and nothing is matched across that gap (the
  lines in progress, both directions, are searched first; so are they when the mapping
  restarts).
- **Regular expressions run in a process of their own:** Python's regular expressions have
  no time limit, and one can take time out of all proportion to the line. So they run in a
  separate process that ser2netweb starts while a mapping has a regular expression rule,
  fed by a thread of its own in pieces, the mappings taking turns: a slow expression on one
  mapping's backlog holds up neither the text and hex rules nor, beyond a piece, the other
  mappings' regular expressions (more than 1 MB waiting for one mapping's regular
  expressions is not searched by them, and its log says how much); a piece already queued
  is searched with the rules the mapping has then (none once it is disabled). Each search
  there (lines of up to 1024 characters together, or 1024 characters of a longer line) may
  take 100 ms of processor time. Lines searched together that take longer are searched again
  one by one; a line (or window) whose own search takes longer is stopped and skipped, the
  rule's other lines are searched, and the mapping's log says so; after three such searches
  in a batch the rest of the batch is not searched for the rule (the log says how much). What
  an earlier look at a line searched already is not searched again. A batch with such a
  search is a strike, but one line gives one strike, however often it is looked at; a rule
  with three strikes within 10 minutes is **switched off**: it is written
  disabled in the mapping (live and in its default in `config.json`, so it stays off after
  a restart), with when and why (`disabled_reason`, shown in the form: *Switched off by
  ser2netweb: …*), the mapping's log says so, and the notification **Content rule switched
  off** (`content_rule_off`; also sent where *Traffic content matched* is ticked) names the
  rule and the reason. On Linux and macOS a processor-time timer stops such a search at
  100 ms, and only that counts: a process held up by a busy or suspended machine is not the
  rule's fault (its batch is tried once more in a new process, then skipped, and the log
  says so). Where no such timer exists (Windows), a search that gives no answer for 5
  seconds ends the process; the rule is tried once more in a new process, and stuck again
  while the process kept the processor busy, that counts as one of the three (a process the
  machine held up is skipped, as above). The other rules of the batch run in a new process,
  waited for as long as it takes to start, and find what is in it. Either way the other
  rules, the data and the web UI go on. The
  process ends by itself when no regular expression rule is left (or ser2netweb stops); a
  standalone build's process runs from the files the program unpacked, without unpacking them
  again.
  Switch the rule on again (tick *On*) once its expression is fixed. When a rule is saved
  (the form, the REST API, a cluster node's edit), each regular expression that is new (or
  changed, or switched on) is first run over test texts of up to 1024 characters (the most
  one search reads; runs of the pattern's own characters too) in a worker of its own: one
  whose search there takes longer than a second, twice, is **refused** (ten times the limit:
  it would be switched off at once), as is one whose test the worker could not finish (held
  up twice) and one that doesn't compile or matches an empty text (it would match every
  line). One that took more than 100 ms there, or more than 25 ms, is warned about (traffic
  like the test text would switch it off, or might on a slower or busier machine). These
  times are this machine's: the same pattern takes several times as long on a Raspberry Pi
  as on a PC. The test of one edit takes at most 5 seconds, and runs before the edit takes
  the configuration's lock, so no other change waits for it; a regular expression it could
  not get to in that time is refused (save fewer new ones at a time). A rule already stored
  is never tested again, so it doesn't hold up an edit of something else; an import or a
  restored backup is not tested either (the strikes at run time switch a slow rule off). The shapes known to take long are **warned about** but taken (the save's notice, the
  REST answer's `warnings`): a repeated
  group with a repeat inside (`(a+)+`, `(\w+\s)*`: write `[\w\s]+`), alternatives inside a
  repeat that can begin alike (`(a|a)*`), two repeats that can take the same characters and
  something after them (`.*a.*b`, `\w+\d+x`: a rule matches anywhere in a line, so a
  leading `.*` is not needed), a back reference (`\1`).
- **How often:** a rule notifies at most once per its interval; the matches in between are
  counted, and the next notification says how many there were (`more_matches`). The content
  notifications have a queue and a limit of their own, 10 a minute for the node, shared
  fairly: the rules that notified in the last 10 minutes share 6 of the 10, each at most its
  part (and 3 a minute), and a rule that didn't (a rare alert, such as a `PANIC` rule) may
  use all 10. A notification the limit holds back waits; its match is written to the
  mapping's log at once. The waiting ones are tried again every tenth of a second or so, the
  rule whose last notification is the oldest first, and go out as soon as there is room,
  with the matches meanwhile counted in them: a rare alert waits at most until the minute's
  first notifications have aged out (longer only when more rare alerts than the limit come
  at once), and a regular rule is not starved by chatty ones. One that could not be queued
  waits the same way. The other events keep their
  own limit, 20 a minute, and *Content rule switched off* goes with them: however many rules
  match, a lost device, a link going down or a rule switched off is neither held up nor left
  out for them.
- **What is sent:** the title *ser2netweb `<node>`: `<mapping>` — traffic content matched*;
  the text names the rule, its type, the direction, the time (with milliseconds) and the
  excerpt — the line around the match (at most 200 characters, `…` where it was cut;
  control characters as `\x1b`), or for hex the matched bytes in brackets with up to 16
  bytes on each side. The
  generic JSON webhook also gets these fields:

  ```json
  {"event": "content_match", "mapping": "PLC-1", "node": "line-3", "detail": "...",
   "mapping_id": "a1b2c3d4e5f6", "rule": "Overheat", "rule_index": 0, "match": "regex",
   "pattern": "TEMP=(\\d+) ALARM", "direction": "from_device",
   "matched_at": "2026-12-12T19:52:07.123+03:00", "excerpt": "TEMP=98 ALARM",
   "excerpt_format": "text", "more_matches": 3}
  ```

  The excerpt is what a device or a client sent, so the chat services get it as plain text:
  Slack with `&`, `<` and `>` escaped, Discord with every Markdown mark escaped and mentions
  switched off, Microsoft Teams in a card element without Markdown; an excerpt can't ping
  anyone, show a link under another text or format itself. Telegram and e-mail get plain
  text anyway.
- **Privacy:** the excerpt is traffic: it goes to the notification services as it is,
  unless Settings → *Notifications* → *Leave out personal data* is on — then
  `content_match` has no excerpt (the rule, the direction, the time and the mapping only;
  the mapping's log keeps it). Make no rule that matches where passwords or other secrets
  are typed (what is sent to a console after `Password:`).
- **Live and default:** the rules are mapping settings, live until saved as default like
  the others ([Live and default settings](live-settings.md)); the rules that run
  are the live ones, read again every second. A rule stored in `config.json` that can't be
  used (written by hand) is
  not used, and the mapping's log says why; the form and the REST API refuse it with the
  reason. A version before 3.6.0 drops the rules when it saves `config.json`; a mapping
  without rules is written as before.

---

**Next:** [Alert mail through Microsoft 365](alert-mail.md) · **Related:** [Features](features.md) · [Traffic history of serial and network lines](line-history.md) · [Traffic history](traffic-history.md)
