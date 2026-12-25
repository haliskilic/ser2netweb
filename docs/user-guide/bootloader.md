---
title: "Bootloader environment: U-Boot (Preview)"
description: "Read, compare and write a board's U-Boot environment through its serial console, from the browser or the REST API: snapshots, profiles, defaults (Preview)."
---

**🌐 [Türkçe](../tr/kilavuz/bootloader.md) · [English](bootloader.md)**

# Bootloader environment

Reading, comparing and writing a board's U-Boot environment through its serial console, from the browser or the REST API (Preview).

> **Preview (3.6.0).** It works and is tested, and may still change. **Tested:** Debian's
> U-Boot 2019.07, 2021.01, 2023.01, 2024.01 and 2025.01 in QEMU (in CI: read, the three
> write methods, saveenv's success and failure, stops, a damaged stored copy) and a U-Boot
> simulator (hush and the simple parser, saveenv's answers per medium and version, Linux and
> `fw_setenv`, custom profiles, busy boards, swapped adapters). **Not tested yet:** real
> boards and vendor U-Boots (other media, other prompts and answers). **Automatic resets are
> off:** a mapping's reset is *none* until an admin sets one (mapping → **More** → **Edit** →
> **Bootloader**). Please report what you see —
> the job's transcript (*Jobs* on the board's bootloader pane; secrets are shown as
> `******`), the board and its U-Boot version — as an
> [issue](https://github.com/haliskilic/ser2netweb/issues). In `GET /api/v1/info` the feature
> `bootloader-env` is also listed under `preview`.

![A mapping console's bootloader pane (Preview): the board's snapshots, two of them compared](../screenshots/12-bootloader.png)

A board's **U-Boot environment** (or another bootloader's or device CLI's settings, with a
custom profile) is read, compared and written through its serial console, from the browser
or the REST API. It builds on the [console sequences](console.md): every
operation is a job that holds the port alone while it runs, is audited and keeps a
transcript.

**Where:** a mapping whose bootloader an admin set (3.8.0: mapping → **More** → **Edit** →
**Bootloader**, below; a mapping set to *none* shows nothing of it anywhere) has, for
operators and admins, a line under its name in the mappings table — its type (**U-Boot** or
**other**) and its status: *same as default* or *differs from default* (its newest snapshot
against its default environment, as *Compare with the default* tells), *not read yet* (no
snapshot), *no default*, *problem* (its default environment can't be used: its profile is
gone, can't be read or is for the other bootloader type), and *not
stored* while a job left the board's RAM environment changed and unsaved — and
**Bootloader** in its row's **More** menu, which opens its console with the bootloader
pane. Viewers see none of it. On the console, the **Bootloader…** button opens the same
pane with **Read from the board**, **Compare with the default**, **Return to default
environment**, **Apply a profile…**, **One variable…**, **Several boards…**, **Snapshots**
and **Jobs**. On a console
that can't type to the device — a read-only mapping, a Modbus gateway, a serial↔serial
bridge — no job runs, and the pane shows what is stored: **Compare with the default**,
**Snapshots** and **Jobs**.

- **Snapshots** lists what was read from this board — the reads, the backups a write keeps
  and the environment after a write — newest first: **View** one, or **compare** one with
  another of this board's, with **another board's** latest or chosen snapshot (pick the
  board, then *its latest snapshot* or one of its own) or with the mapping's **default
  environment** (when it has one; as *Compare with the default* does for the latest one:
  in merge mode only the default's variables, never the protected ones). Admins also
  **save one as a profile** or delete it.
- **Jobs** lists this board's jobs (or every board's, *Show: every board*: also a deleted
  mapping's, while they are kept): their state, **Details** (the result, as when it ran),
  the **Transcript** and **Stop** for a running one.

**Settings → Bootloader profiles** (operators read, admins edit; viewers don't see it)
keeps the **profiles** — view, add, edit, delete, and **Several boards…** on each to apply it
to many mappings at once — and the **reset queue** with the power-on requests still waiting
and the power-on store's alarm. Up to 3.7 these were on a **Bootloader** page in the top bar,
with the snapshots and the jobs; its address, `/bootenv`, leads to Settings → Bootloader
profiles now.

![Settings → Bootloader profiles: the profiles and the reset queue](../screenshots/12-bootloader-profiles.png)

**A mapping's bootloader** (3.8.0; mapping → **More** → **Edit** → **Bootloader**, admins only —
operators don't see this part of the form; they can read the settings, without the secret
fields, through the REST API). **Bootloader**: *none* (the default: no job
runs on the mapping, and nothing of the bootloader is shown for it), **U-Boot**, or
**other** (another bootloader or a device's command line, driven by commands of its own).
For U-Boot and other it shows:

- **Default environment:** a profile of the board's type (or *none*; one that can't be read
  is listed with its problem, not offered), the mode a return to it uses (merge or exact),
  the RAM address for method A, the values of the profile's parameters for this board (an
  empty one is not stored: a job takes the parameter's default as the profile has it then,
  and a parameter without a default needs a value) and the identity the board must report
  (its expected `serial#` and `ethaddr`). Another bootloader type drops a default
  environment of the other type when the form is saved (DELETE), unless a profile of the
  new type is chosen.
- **Connection:** the bootloader's prompt (learnt from the board when empty), how long a
  command's answer may take, the autoboot text (a regular expression; the built-in one
  knows U-Boot's usual texts) and how the autoboot is stopped — a key (Space, Enter,
  Ctrl-C) or the **stop string** of `AUTOBOOT_KEYED` (a secret field).
- **Reset:** *none — no job resets the board* (the default), its reset command, a DTR or RTS
  pulse (its length and polarity) or a **webhook** — a switchable power outlet — as one
  request or two (power off, a wait, power on), with the webhooks' URLs and an extra header
  line as secret fields; the wait after a reset.
- **Pacing and line limits** (folded): pauses per character and line, the echo check, the
  console's line limit (256) and word limit (16) for `setenv` lines.
- **Linux login** (folded; method C): the user, the password (a secret field), the shell
  prompt, `sudo`, the `fw_printenv` / `fw_setenv` commands and a folder for temporary
  files.
- **Commands of the other bootloader** (type *other* only): how a variable is set, deleted,
  stored and listed, the regular expression that reads one variable from the list, the
  factory reset, the quoting of values and the device's error texts.

![A mapping's form: its Bootloader part (U-Boot, a default environment, a two-step webhook reset)](../screenshots/12-bootloader-form.png)

**Secret fields** are never shown: the form says whether one is **set**, a blank field keeps
it, **Remove the stored value** clears it. These settings are **saved at once** when the
mapping is applied — **Apply** or **Apply and save as default**, for a new
mapping **Create mapping** or **Create and save as default** — and
are **no part of the mapping's live and default settings** ([Live and default
settings](live-settings.md)): *Back to default* and a restart keep them. Each
change of them is a version of the [change history](change-history.md), shown under the
mapping (since 3.9.0), and an admin's *Restore as it was* of the mapping brings them back
too. When only the Bootloader part changed, only it is saved: the mapping itself is not applied
again, so its clients and a job on the board go on; a refusal is shown at its field, the
form stays open. A mapping's **Copy** gets them (secrets included; they stay on the server)
— not the reset webhook's URLs and header line: a copy's webhook reset is *none* until an
admin gives it its own outlet, so it never switches the original board's power — and its
default environment's profile, mode and RAM address, not its values and identity, which are
the other board's. **Settings → Mappings export / import** (3.9.0) carries them with the
mapping too — never the secret fields — with its default environment and the profile it
names; only an admin's import takes them (*Bootloaders travel with their mappings* in
[Configuration & state files](configuration.md)). When the mapping was saved
but its bootloader settings were refused, a notice says so and the form opens again with
what was typed and the reason at its field; the form counts as unsaved until they are saved. A form opened before these settings were
changed elsewhere (another admin, a tab, the REST API) is refused and says so; saving it
again replaces that change. Settings this version can't read (a hand edit, a field of
another version) open with what can be read: saving replaces them. Setting a mapping to *none* keeps the rest
of its settings (and its default environment) for when it is set back. Jobs run only on a
network mapping that is not read-only and no Modbus gateway, while it runs; on any other the
pane shows the stored data only. The REST API's calls are `GET` / `PUT
/api/v1/mappings/<id>/bootloader` (see [REST API](rest-api.md)).

**Profiles** are named lists of variables (`name=value`; `name=` deletes it) with
parameters such as `{ipaddr}` or `{serial}` (kinds and checks as a sequence's). `${loadaddr}`
is U-Boot's own variable reference and stays as it is; `{{name}}` is the text `{name}`. A
profile is written by hand, imported from a text (`fw_printenv` output as it is; U-Boot's
`printenv` — recognised by its last line, "Environment size" — and `env export -t` escape a
backslash as `\\`: the latter needs the export format) or saved from a snapshot or a text — then its values mean exactly what they say
(their braces are written `{{…}}`); a text or file applied as it is has no parameters. Its options say how it is written: the method, the RAM address
for method A (default `${loadaddr}`; without one, `${kernel_addr_r}`, `${scriptaddr}`,
`${pxefile_addr_r}`), the
protected variables, saveenv and the check after a reset. **How the board is reached is the
mapping's** (3.8.0, mapping → **More** → **Edit** → **Bootloader**, above; up to 3.7 a profile's):
the prompt (learnt when empty), pauses per character and line, the echo
check, the console's line limit (256) and word limit (16) for `setenv` lines, the reset
(**none — the default: no job resets the board**; or, set by an admin, the board's reset
command, a **DTR or RTS pulse** with its polarity and length, or a **webhook** — a
switchable power outlet; *Reset the board first*, `reset: true` and the check after a reset
need one), the autoboot text and how it is stopped (a key,
or the keyed stop string of `AUTOBOOT_KEYED`), and for a board that runs Linux the login and
the `fw_printenv` / `fw_setenv` commands. Every job uses them, whatever profile it applies.
A profile from 3.7 still carries its own in `config.json`, unused (its editor says so; they
are kept for a downgrade). **Secret fields** — the autoboot stop string, the
Linux password, the webhooks' URLs and header line — are kept like the other passwords in
`config.json` (`bootenv.boards.<mapping id>.credentials`), never shown (REDACTED in the pages,
the REST API and the change history; an empty field keeps the stored one). A webhook's
body is no secret field and operators see it: put an outlet's API key in the header line
or the URL. A URL has no user name and password in it (`http://user:password@…` is refused
when it is saved): put them in the header line, as `Authorization: Basic …`. Parameters in a webhook's URL (its path and query only: never its scheme or
host) and body are the **mapping's default environment's values** — an admin's, never an
operator's, who would choose the outlet that is switched — URL-encoded in the URL, as JSON
strings in a JSON body (whose parameters must be inside its strings), URL-encoded in
another body. The job's
transcript shows the stop string and the password as `******`; the traffic history records
the bytes as they were sent.

**Webhook resets in one or two steps, through a queue per PDU.** A webhook reset
(`options.reset.method` `"webhook"`) is either **one request** (`webhook_mode` `"single"`,
the default: a PDU's power-cycle call — *Reset webhook URL*, `webhook_method`,
`webhook_body`) or **two** (`"two_step"`: a power-off request — *Power-off webhook URL*,
`off_method`, `off_body` —, then `off_s` seconds without power (0–300, default 5), then a
power-on request — *Power-on webhook URL*, `on_method`, `on_body`); both steps take the
header line and the parameter rules above; a webhook reset without its URLs is
refused when the mapping's bootloader settings are saved. `off_s` must be longer than any delay the PDU adds by
itself (a "delayed off" or sequencing setting), or the power-on request may come first.

Every request goes through the **reset queue** of its target (scheme, host and port, as
written: one PDU by name and by address, or over http and https, is two targets): one
request at a time per PDU and at least one second after the request before it (its start
and its end), first come first served, so ten boards reset at once never send ten requests
to one PDU together; requests to different PDUs go side by side. An admin sets both in
Settings → Bootloader profiles (*Reset queue*, `PUT /api/v1/bootenv/settings`, kept in
`config.json`'s `bootenv.reset_queue`; not a live setting; a change reaches the requests
already waiting),
and how long a request may wait (default 300 s): one that waits longer fails the reset step
("… waited … in the reset queue … and was not sent"). The job's progress shows its place in
the queue. A two-step reset queues its power-off and power-on requests separately — its
board's wait is outside the queue, so other boards' requests go out meanwhile. Two mappings
whose resets switch the same outlet (the same resolved URLs: one board with two consoles)
never get in each other's way: a job on a mapping whose bootloader settings reset it by
webhook holds that outlet for its **whole run** (in a bulk by serial# not while it waits for
the other boards' serial numbers), so a job on the other
mapping waits until it ended ("another job on a mapping that switches the same outlet is
running") and can't cut the power while the first one writes or saves. (A mapping whose
reset is no webhook holds nothing: give both consoles' mappings the same webhook reset.)

**A board is never left powered off.** Before the power-off request goes out, a record is
written to the data folder (`bootenv/power-on.json`, atomically, off the event loop, in a
folder only ser2netweb's account can read — on Windows too; several resets at once never
lose each other's records, and a reader never waits for a disk write). It
holds the mapping, the profile the job applied and its parameter values, and the power-on
request **pinned** as it was resolved — method, URL, body and the header line (the same
trust as `config.json`'s credentials) —, so the outlet that was switched off is the one
switched on. Each try compares it with what the mapping's bootloader settings resolve to
now: when only the
header line's value differs (a rotated token) the new one is used by itself; any other
difference — another URL, body or method, another header name, or a header that can route
the request elsewhere (`Host`, `Forwarded`, `X-Forwarded-*`), a mapping deleted, set to no
bootloader or no longer resetting in two steps — keeps the pinned request and says so on
the pane and in Settings → Bootloader profiles (the PDU's address
for admins only; the comparison is made again whenever a page is opened, so settings
edited since the last try are seen at once), and an admin may explicitly **use the current
request of the bootloader settings** instead: the dialog shows both requests — the method,
the PDU (scheme, host and port), a fingerprint of the URL (`#…`, the same for the same URL;
a webhook URL's path and query are never shown, as in the settings: keys sit there too, like Home
Assistant's `/api/webhook/<id>`) and the body —, the admin confirms, and the server refuses
(409, "look again", with the record as it is now, so confirming again can succeed) when the
record or the settings changed since the page showed them (`POST
/api/v1/mappings/<id>/bootenv/power-on` with `{"use_current": true, "token": …, "expect": …}`
as an admin's `GET` gave them — the requests and the digest only while a re-target is
offered; audited with both targets). A try of the older request still under way then never
removes the re-targeted record: the new request is sent next, and the admin's answer is its
answer.

The power-on request goes once the board's own power-off request has *ended* — also when
two requests at a time are allowed — whatever happens next: the off failed (a refusal, 4xx,
means the board was most likely not switched off — said so —, but the on goes all the
same), the job was stopped or failed during the wait (then at once, after the queue's gap),
or ser2netweb is stopping. Power-on requests go **ahead** of the others in the queue and
are **never timed out** there. While the reset's job is still in its wait the record is
**its job's**: the pane and Settings → Bootloader profiles say "a two-step reset is in
progress", and an admin
can neither send it again nor cancel it (stopping the job sends it too). A try that fails —
any answer but 2xx, no answer at all, or anything that is not HTTP (a mistyped port that
reaches SSH, a TLS error) — is **retried in the background**, 5 s later, then 10, 20 … up
to every 5 minutes, without end, until it is answered or an admin cancels it; the retry
loop is watched and restarted should it ever end by an error. Each failure is logged, shown
on the mapping's bootloader pane and in Settings → Bootloader profiles, and sent as the
notification
*Board may be powered off* (`board_power_off`: one per PDU, naming its boards; on by
default, and also sent where *Serial device lost* is ticked), where an admin can **send it
again** now or **cancel** it after checking the board's power (`POST` / `DELETE
/api/v1/mappings/<id>/bootenv/power-on`, the cancel needs the `token` shown; both audited
with the admin's name and the outcome). Until then the next job on that mapping (or on its
outlet) sends it first and does nothing else until it is answered — a stop ends the job's
wait, not the request — and once it restored power the job catches the board's boot as
after a reset; the job's refusal says why, whose record it is (another mapping's on the
same outlet, maybe) and how to clear it. A background try waits at most a minute for an
outlet a running job holds (then it is a failed try, retried). The record of a mapping that
was deleted stays (listed in Settings → Bootloader profiles, retried) until an admin
cancels it.

At a **server stop** the power-on requests go first: a reset still in its `off_s` wait ends
it at once and sends its power-on (a shorter time without power beats a board left off),
the kept ones are sent, and no new power-off goes out (a reset about to switch a board off
fails cleanly: "ser2netweb is stopping"). They go on beside the rest of the stop — the jobs
that wait for saveenv's answer get it first (at most 30 s; one that has not answered by
then is cut off with its job, and its board stays marked), then the jobs, the mappings and
the ports stop — and the ones not answered by then get a last wait at the very end: per
PDU about 3 s and the admin's gap each, plus 10 s, at most 110 s. They keep the admin's
gap when they fit that and a shorter one (at least 0.5 s) when they don't. Both waits come
on top of the 20 s the rest of the stop has (5 s of HTTP stop before it), so neither cuts
it short; that is time enough for several dozen boards. The shipped systemd units set
`TimeoutStopSec=180` and `docker-compose.yml` `stop_grace_period: 180s` (`docker run
--stop-timeout 180`), which cover both waits and the traffic history's own 4 s with 11 s to
spare (169 s at most), as do the snap, the OpenRC scripts of the Alpine and Gentoo recipes
(`retry="TERM/180/KILL/5"`) and the Homebrew service (`stop_timeout 180`); Windows waits as
long as the stop reports progress. A service manager that kills the stop sooner (systemd's
default 90 s, Docker's 10 s, OpenRC's 5 s, MacPorts' startup item 20 s, a FreeBSD shutdown's
`rcshutdown_timeout` of 90 s for all services — `service ser2netweb stop` itself waits)
leaves the rest on disk. Whatever is not answered stays on disk and goes first at the
next start, before any job runs on its mapping. A `power-on.json` that can't be **parsed**
is an **alarm**: it is moved aside (`power-on.json.bad-<time>`, never overwritten), logged
and notified; the records that can still be read from it are written back for an admin's
review (send or cancel each, after checking the board — they survive restarts, and one that
was handled does not come back); jobs that can reset a board by webhook are refused until an
admin has checked the boards' power and acknowledged it (Settings → Bootloader profiles,
`DELETE
/api/v1/bootenv/power-on/unreadable`; the bad copy is kept, its header lines blanked) —
also after a restart. One that can't be **read**
(its permissions, an I/O error) is never moved or written over: the alarm says so and it is
read again every 30 s. Every webhook request is in the audit log (`bootenv_reset_request`:
the mapping, the step, the target, the HTTP status and on whose behalf). Command and DTR /
RTS resets don't use the queue; webhook requests never go through an HTTP proxy (the header
and the URL are secrets).

**What an apply does**, in order (each step is shown with the job's progress):
1. **Reach the prompt:** first listen — a board that keeps printing (a boot, a flash write)
   is left alone and nothing is sent — then **Ctrl-U** (what someone left typed at the
   console is dropped, not run) and a **blank line** (an empty command). Never a bare
   Enter, which U-Boot reads as "repeat the last command" (`run`, `sf`, `nand`, `env`,
   `tftpboot` … repeat), except at a login prompt. Ctrl-C only where nothing can be
   running: at a hush continuation prompt (`> `, an open quote someone left; its half line
   is dropped, not run) and after the job's own line was cut off (before a rollback types
   anything). **A board that does not answer is not reset:** it may be running someone's
   command (`sf erase`, `mmc write` poll only for Ctrl-C), so the job stops ("the board
   does not answer"), unless it was asked to reset (`reset: true`), the mapping's
   bootloader settings have a reset, nobody is connected and nobody sent the board anything for 60 seconds — also
   through a session that has ended, or before the mapping was restarted — and then it says
   so before it resets. A board whose prompt answers but runs
   Linux while method A or B was chosen is reset as its bootloader settings say (a read only when asked
   to; an apply unless someone else uses the board or sent it something in the last 60
   seconds, or `reset` is false); then the autoboot text is caught, the stop key or string
   sent, and the boot text read: "bad CRC, using default environment" means the stored
   environment was not loaded — no job saves over it (the mapping is marked) unless an
   admin forces it; restore a snapshot.
2. **Probe:** `version`, `help` (env import, env default, loady, loadx, crc32, saveenv),
   the parser (hush or the simple one), the environment's size and limit, `bdinfo` (DRAM,
   relocaddr, the stack).
3. **Backup:** `printenv -a` (variables whose name starts with "." too — `.flags`,
   `.callbacks`; plain `printenv` where -a is missing, with a warning), kept as a
   **snapshot** with the board's identity (serial#, ethaddr, board, version); restoring it
   is an exact apply of that snapshot. Such hidden variables are never written or deleted
   (an exact apply leaves them, a factory reset deletes them: they are in the backup). U-Boot
   prints its environment escaped (a backslash as `\\`, a line break as a backslash at the
   end of the line) and ends it with "Environment size": both are read so, and a printenv
   without that line (cut short) stops the job before anything is written. The line also says
   how long the list is: when characters were lost on the way it is read once more, and when
   some are missing again the job stops there. So does an apply whose backup can't be kept
   on this computer's disk (full, not writable).
4. **Checks**, before anything is written: the environment's size after the apply, the
   board's identity (an expected `serial#`), protected and write-once variables, the RAM
   address inside DRAM and below U-Boot's own memory (method A only with a known DRAM or an
   admin's literal address), values a `setenv` line can carry (a single quote, blanks in a
   row for the simple parser, line length), every protected value that has to be written
   back (a factory reset clears them all, `ethaddr` and `serial#` included), `baudrate`
   (changing it loses the console: force only), and on Linux a `fw_printenv` that shows its
   default environment ("bad CRC": refused unless forced). A failed check writes nothing.
5. **Write**, by the method chosen automatically or fixed: **A** — `loady` (YMODEM; `loadx`
   = XMODEM when it is missing) of the text to the RAM address, `crc32` compared with ours,
   `env import -t` with the true size; **B** — `setenv` a line each, escaped for the parser,
   paced and always echo-checked; **C** — the board runs Linux and its autoboot is not
   stopped: the script goes over the console base64-encoded in a here-document (no value
   byte reaches the shell), its `cksum` is checked, then `fw_setenv -s`; the temporary file
   is removed and the login this job made is closed. Auto takes A when the board has `env import`, loady and a safe RAM
   address, else B; a board found in Linux takes C.
6. **Read it all back** and compare with what was meant — every variable, not only the
   profile's: a difference stops here, before `saveenv`.
7. **`saveenv`**: on hush it is sent as `saveenv && echo s2n-saved-<nonce>` and counts as
   stored only when the nonce comes back — saveenv's own return code (every failed save
   returns failure, also those that print nothing). Its answer is read too, as U-Boot's
   sources print it for each medium and version (2018.03 and later end with OK or
   `Failed (n)`; older ones with the medium's own lines — NOR flash's "Protected 1
   sectors", a redundant SPI flash's "Valid environment: 2"; "No MMC card found", "** Bad
   device" are failures — also when the nonce came back; a NAND's "Skipping bad block" is
   not). On the simple parser (no `&&`) the answer alone decides, and one that is neither a
   known success nor a failure means the stored environment is **unknown** (never
   "stored") — so is nothing at all after "Saving Environment to …" (an EEPROM, NVRAM or
   DataFlash prints nothing on failure either). A failure is tried once more after another
   read-back of the whole environment (every variable as intended, not only the profile's)
   — not when saveenv's answer says U-Boot fell back to its default environment (a failed
   SPI flash probe: then never save, reset), nor when the RAM environment changed.
   A board without stored environment shows "applied, not persistent". Optionally **reset
   and check again** (the stored copy read back after a reset; when U-Boot then says "bad
   CRC", the stored copy is damaged). A stop while saveenv runs does not cut it off: its
   answer is waited for; a stop while its line is still being typed clears the line
   (Ctrl-U) and rolls back — saveenv never ran, nothing is waited for. While a job waits for
   it, the mapping is not restarted, a server stop waits (at most 30 seconds, before it
   stops the jobs; its own 20-second limit grows by that wait) and an update waits for
   every running bootloader job (closing the port drops DTR and RTS, which reset a board
   wired for it).

**Nothing is stored before `saveenv`, and a failure is rolled back:** before a job first
changes the board's RAM environment, the board on that mapping is marked on disk as having
**unsaved changes** (shown on the console's pane; the mark holds the board's serial# and
ethaddr, so a board that moved to another port — USB adapters that came back in another
order — is still known, and a different board on the marked mapping is not held back); the
mark goes when `saveenv` stored them or the job rolled them back. A mark file that can't be
read counts as a mark. When a job fails or is stopped after its first change, the board is
reset (when the mapping's bootloader settings have a way to and the job may) or what changed is put back from the
backup (a variable is deleted only when the backup proves it was not there), and checked.
When that can't be done — or ser2netweb stops, crashes or loses power in the middle — the
mark stays, also across a restart: no job runs `saveenv` there — it would store those
changes too — until a job reset the board (*Reset the board first*, `"reset_first":
true`), the board was found running Linux, or an admin clears the mark after resetting it.
Only evidence about **the same board** clears a mark: its serial# or ethaddr (or, for a
board that has neither, its mapping). A reset, a rollback or a Linux read of another board
— on the marked mapping or elsewhere — leaves it.

When `saveenv` was sent and did not report success (a flash error, a timeout, a stop, an
answer that proves nothing), the stored environment is **unknown** and the board's RAM
holds the only copy known to be right. The job, every later job on that board and every
refusal say so: **do not reset or power off the board — run a pull, or retry `saveenv`**
(apply again: the read-back is checked first; or `saveenv` at the console). Until it is
stored, no job resets that board — not a reset first, not one asked for, not a rollback's —
unless someone acknowledges the loss: *A reset may lose what saveenv left unstored in RAM*,
`"ack_unsaved": true`. Storing it (any job's saveenv that succeeds) clears the mark; so
does an admin's. A power cut *during* `saveenv` on a board with a single environment copy
makes U-Boot start with its default environment ("bad CRC"): restore the backup snapshot;
redundant environments are safe.

**A new board** whose environment was never saved starts with "bad CRC, using default
environment" — the same text as a damaged copy, so a job stops there. An admin who knows it
is a new board ticks *New board* (`"new_board": true`): the job then stores the profile over
U-Boot's default environment (a warning says so).

**What reaches the board:** variable names are letters, digits and `_ . : / + @ % , # -`
(not starting with `-` or `#`, which `setenv` reads as a flag and `env import` as a
comment) and quoted on every command line; a single variable is read from the whole
`printenv`, never named in a command; values never hold a control character (Ctrl-C, Esc,
a line break); a value with a backslash or a single quote is written by method A (env
import) only — U-Boot's parsers read a backslash even inside single quotes; another
bootloader's quoting (its commands in the mapping's bootloader settings) is for the command
line those commands drive — `single` (no single quote
or backslash), `double` (`\ " $` and backticks escaped, no `!`), `backslash`, `none` (plain
values only) — and its values never start with `-` (an option to the template's command);
a `none` value has no word starting with `-` either; the reset command is a fixed command
without parameters; a reset webhook's redirect is not
followed.

**Modes:** **merge** (only the listed variables change), **exact** (the others are deleted,
except the protected ones and what U-Boot sets while it runs — `ver`, `stdout`, `filesize`,
`baudrate` …), **factory** (`env default -a`, then the profile on top). **Protected
variables** — `ethaddr`, `eth*addr`, `serial#` and the profile's own — are read before and
written back after every mode, factory included; a profile value for one the board already
has is not written (a warning says so) unless an admin **forces** the job, which also makes
the factory reset `env default -f -a`. A board without the variable gets it (a new board's
MAC address from `{mac}`).

**A mapping's default environment:** an admin assigns a mapping a profile of its
bootloader's type, that board's parameter values, the mode it returns to it with (merge, or
exact), the RAM address and the expected `serial#` and `ethaddr` (mapping → **More** → **Edit** →
**Bootloader**). **Return to default environment** applies it; operators may run it in the
mode the admin chose. *Compare with the default* shows how the board's last snapshot
differs from it, and the mappings table shows the outcome as the row's status.

**Several boards:** one profile (or each board's default environment) on many mappings at
once; the values per board from a table or a CSV whose rows are keyed by **mapping** (id or
name) or by the board's **serial#** — then each board takes the row of the serial# it
reports, and one without a row stops before writing; every board reads its serial# before
any of them writes (at most 10 minutes; a board whose job ended before it began is not
waited for), and two boards that report the same one both stop (cloned environments).

**Who may do what:**

| | viewer | operator | admin |
|---|---|---|---|
| See profiles (no secret fields) and snapshots | – | yes | yes |
| Read a board, compare | – | yes | yes |
| Apply a saved profile in merge mode, one variable, the default environment | – | yes | yes |
| Exact or factory mode, force, a RAM address, an environment that is no saved profile | – | – | yes |
| Profiles, default environments, deleting snapshots | – | – | yes |
| Read a mapping's bootloader settings (no secret fields; the REST API) | – | yes | yes |
| A mapping's bootloader settings (type, reset, autoboot, login, secret fields) | – | – | yes |

A REST API token with the scope **Bootloader: apply** (Settings → REST API token →
More tokens, made by an admin) reaches only these calls and applies there as an admin does, in
every mode — for
provisioning scripts; it doesn't edit profiles, defaults or a mapping's bootloader
settings. An operator's `expect` adds to the identity an admin gave a default environment,
never replaces it. Every job uses the mapping's own bootloader settings (its reset, webhook
and login), whoever runs it and whatever profile it applies.

**Stored:** the profiles, the default environments and (3.8.0) the mappings' bootloader
settings (`boards`) in `config.json`'s `bootenv` section
(written at once, not a live setting; a release before 3.6.0 drops it at its first save),
the snapshots under the data folder's `bootenv/<mapping>/` (the last 100 per mapping), the
jobs with the console's (`jobs/`). Audit records: `bootenv_job` / `bootenv_job_end` for
every job, `bootenv_profile_add` / `_update` / `_delete`, `bootenv_default_set` /
`_clear`, `bootenv_board_set`, `bootenv_board_migrated`, `bootenv_snapshot_delete`,
`bootenv_bulk` (`api_` from the REST API).

**Upgrading to 3.8.0:** the first start of 3.8.0 (on a `config.json` an older release wrote)
gives each mapping its bootloader settings once, and saves them (with a backup, as every
save): a mapping with a default environment gets the connection settings of that profile —
its reset, autoboot, prompt, pacing, Linux login and secret fields — and its type; one
without, whose bootloader was used before (snapshots, a mark, a power-on request or a
bootloader job in the data folder), gets U-Boot with the built-in settings, as its reads
had; every other mapping gets *none* and shows nothing of the bootloader. The start-up log
names each mapping that got settings (and from which profile), the audit log has one
`bootenv_board_migrated` record with the counts. Check them at mapping → **More** → **Edit** →
**Bootloader**: a profile that several mappings shared gave each of them a copy. The
profiles keep their old connection settings in `config.json`, unused. **Going back to
3.7.2** keeps working, but loses what was set in 3.8.0: 3.7.2 runs from the profiles'
connection settings as before (a change of a mapping's bootloader settings made in 3.8.0
is not there) and drops the mappings' settings at its first save — the next start of 3.8.0
makes them again from the profiles. A default environment removed in 3.8.0 is gone in 3.7.2
too.

**Tested against** a U-Boot simulator for the odd cases (no env import, the simple parser,
no crc32, no saveenv, write-once variables, keyed autoboot, overflow, lost characters) and,
in CI, Debian's U-Boot builds 2019.07, 2021.01, 2023.01, 2024.01 and 2025.01 for QEMU's
32- and 64-bit Arm machines (`.github/workflows/bootenv-qemu.yml`).

---

**Next:** [CAN buses](can.md) · **Related:** [Console commands and sequences](console.md) · [REST API](rest-api.md) · [Use case: console server](../use-cases/console-server.md)
