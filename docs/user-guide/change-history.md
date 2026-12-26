---
title: "Change history: compare and restore versions"
description: "Every saved configuration is a version: see who changed what and when, compare any two, and restore a mapping or a CAN bus from a version as a live change."
---

**🌐 [Türkçe](../tr/kilavuz/change-history.md) · [English](change-history.md)**

# Change history

Every saved configuration is a version: who changed what and when, the differences between any two, and a mapping or a CAN bus restored from one.

Every change saved to `config.json` keeps the file as a configuration backup (the newest 50;
with *Retention* older ones go, never the newest 5; besides them the versions an admin
keeps): each one is a **version** of the defaults. **Change history** (Settings → *Change history*, a mapping's form, a CAN bus's page)
lists them newest first, next to **Live** (what runs now, with the
[live changes](live-settings.md)) and **Default** (what `config.json` holds, what a
restart runs):

![Change history: the versions with who wrote them, and what changed between two of them](../screenshots/14-change-history.png)

- **When, who, what:** each version's time (UTC), the release that wrote it, what changed
  from the version before it (each mapping and CAN bus added, deleted or changed, each
  settings section) and who wrote it, noted as it is written (`backups/authors.json`): the
  account and how — the web UI (with the request), a REST API token (its name), another
  cluster node (and who acted there), the command line, a SIGHUP, ser2netweb itself (the
  start, an account that expired), or `config.json` edited outside ser2netweb (kept before a
  save replaced it). A version written before 3.6.0 has no author noted: it shows the audit
  records written within seconds of it instead (`mapping_save_default`,
  `config_backup_restore`, …; no sign-in, read or download). The Live row lists the audit
  records of its live changes since the newest version. A reload of `config.json` (SIGHUP, `--reload`, *Reload
  config.json*) keeps the file it applied as a version too. A timed capture's begin and end
  take no version of their own when nothing else changed (they update the newest, which
  keeps its time and author). A mapping written by hand without an `id` gets one derived
  from its kind, name, serial port(s) and network port (a CAN bus: from its name and
  adapter; a periodic frame or alert rule: from its content), the same at the start, at a
  reload, in a restored backup and in the history, also after edits or deletions of the
  other items, so its versions compare and restore alike; changing one of those settings
  gives it another id. Any change saved here writes the ids into `config.json`. What changed
  into each version is worked out once, in the background, in a short-lived process of its
  own: right after a start, a big configuration's older versions show *Being worked out*
  for a few seconds.
  This node's identity (`instance_id`) and session key are no settings and never show as a
  difference.
- **Differences:** *What changed* compares a version with the one before it, *Compare with
  live* with what runs now; any two can be picked. Per mapping, CAN bus and settings section
  each setting that differs is shown with its two values (a mapping or bus only one version
  has: the settings in which it differs from a new one's). Lists of objects are matched by
  their id, user name or name (`users[alice].role`, `pools[lab].port`), else by position. A
  password, secret, key, token, hash or webhook URL is never shown, only `********` when it
  is set. A timed capture's end is no setting.
- **A mapping's bootloader** (since 3.9.0): its board settings and its default environment
  ([Bootloader environment](bootloader.md)) are part of the mapping here, as on
  its form — saved at once, as every change of them, so each change is a version of its
  own. Its fields are listed under the mapping as `bootloader.type`,
  `bootloader.options.<option>` (`bootloader.options.prompt`,
  `bootloader.options.reset.method`, `bootloader.options.autoboot.key`, …),
  `bootloader.custom.<template>`, `bootloader.credentials` (all its secrets — the stop
  string, the Linux password, the webhooks' URLs and header — as one value, `********` when
  any is set) and `bootloader.default.profile`, `.mode`, `.ram_addr`, `.values.<name>`,
  `.expect.<name>`; a mapping added or deleted lists where its bootloader differs from none.
  A version that changed only a mapping's bootloader shows *Mapping “…”: its bootloader
  changed* and is in that mapping's own history (its form's *Change history*). A board set
  for a mapping that was only live then (added and not saved as default yet) shows under
  that mapping, by its name now. The settings section **Bootloader profiles** (`bootenv`)
  keeps the profiles and the reset queue (admins). A version written before 3.8.0 is read
  with the board settings the 3.8.0 upgrade made of it: from its profiles' settings, and
  U-Boot where the mapping's bootloader had been used. Which had been used: those the
  upgrade's start-up save gave U-Boot with the built-in settings, when the first version
  after it written by 3.8.0 or later is that save (noted as written by ser2netweb itself at
  its start; after a downgrade and another upgrade, that upgrade's), and those whose
  bootloader left a trace (a snapshot, a job, a power-on request) dated before that first
  version — an upgrade that had nothing to save leaves none, so the first change after it
  shows as the change it is; with no version of 3.8.0 or later at all, what the bootloader
  left in the data folder, as 3.8.0 reads it. So the upgrade shows no board as added, and
  a restore from such a version brings those. A kept version written before 3.8.0 notes
  which had been used with its mark when it is kept (`upgrade_used` in `backups/kept.json`),
  so it reads, lists and restores the same once the upgrade's save is pruned or deleted.
- **Restore one mapping or CAN bus:** *Restore as it was* puts it back as the version on the
  left has it. It is an edit like any other: **live** (*Save as default* keeps it after a
  restart), checked as an edit is (ser2netweb's own ports, a serial port another enabled
  mapping uses, MQTT client IDs and topics, a CAN bus's ports; refused, nothing changes),
  applied at once and audited (`mapping_restore`, `can_bus_restore`; the REST API's with
  `api_` in front). A mapping or bus deleted since comes back as new, after its neighbour in
  that version. Whether it runs stays as it is now (start and stop are live, like a capture's
  end); one that comes back runs as that version had it. **Secrets, accounts and tokens are
  never restored this way:** the secret fields (MQTT and TLS key passwords) are taken from
  the current mapping or bus — the live one, else the default (one deleted live only) —
  never from the old version, and only where the version uses the same endpoint (the MQTT
  broker's host, port, user, TLS, hostname check and CA file; the client key; the TLS key
  file): restoring a version that pointed at another broker, or checked it less, leaves the
  password empty rather than sending the current one there. A restored CAN bus never sends
  by itself anything it doesn't send now, judged by what the bus does, not only by its
  settings: listen-only and loopback stay on when they are on now; a periodic frame the
  version has on that the bus doesn't send now exactly so (the same identifier, data and
  interval: one stopped by hand, or another frame under the same id) comes back off — when
  the bus sends nothing of its own now (stopped, listen-only, transmission off), one the
  live settings have on exactly so stays as it is; the rest-bus simulation's start with the
  bus comes back off when the simulation doesn't run now and the restore would start it;
  transmission itself stays off when it is off now. Someone starts them again on its page;
  the page says which before and after the restore (`transmit_off` in the REST answer). One
  restored as new has them empty. The page (before and after the restore) and
  the REST answer (`secrets_missing`: the field, and why: `none`, or `endpoint` with the
  settings that differ) name the fields to fill in. A CAN bus's database files that are no
  longer stored are left out
  (the notice names them). To bring back a whole configuration with its accounts, use
  Settings → *Configuration backups* (admins).
- **Keep a version:** an admin keeps a version for good with **Keep…** on its row, with a
  note of up to 200 characters on one line (optional), and *Keep this version*. A kept
  version is never deleted by the limit of 50 versions or by *Retention*, and counts toward
  neither (so up to 50 others stay besides it, and with *Retention* the newest 5 others);
  Settings → *Configuration backups* doesn't delete it (*Delete all backups* leaves it)
  until it is released with **Stop keeping**; **Edit note…** changes its note. At most 10
  versions are kept: one more is refused until another is released. A note is plain text:
  no line breaks, control or format characters (such as a bidi override or a zero-width
  space). The list marks it *kept* with its note — for every role, viewers too — and
  operators and admins also see who kept it and when. Taking a deleted account out of the
  backups (*Remove it from the backups*, which also offers a name only a kept version's
  *who* still holds) leaves the version kept and takes that account's name out of who kept
  it (the note stays as written); the begin or end of a timed capture right after the newest
  version was kept writes a version of its own instead of updating the kept one. The marks are stored in
  `backups/kept.json` (`{"<backup>": {"note", "by", "time"}}`, next to `authors.json`);
  keeping and releasing are audited (`config_version_keep`, `config_version_release`; the
  REST API's with `api_` in front). A `kept.json` that can't be read (edited by hand and
  broken, its permissions) is never taken for "nothing kept": until it is fixed or removed,
  no backup is pruned or deleted — `backups/` grows with every change until then —,
  keeping, releasing and *Remove it from the backups* are refused, `all.log` has a WARNING
  and the Change history page and Settings → *Configuration backups* tell admins (the REST
  API: `"kept_unreadable": true` in `GET /config/versions`).
  Keeping a version written before 3.8.0 also notes how its upgrade set up the bootloaders
  (see the version before 3.8.0 above); while the upgrade's save can't be read it is refused
  (try again; the REST API: `409` `unreadable`).
  A release before 3.9.0 ignores the marks: it prunes and deletes a kept version as any
  other (*Going back to an older version* in [Configuration & state
  files](configuration.md)).
- **Who sees what:** every role opens the page. Viewers see the versions and which
  settings of the mappings, CAN buses and port pools differ — on the web page without the
  values, as only operators open a mapping's form; a viewer REST token gets the values with
  secrets masked, as its `GET` of a mapping does; operators also the values, who wrote each
  version (the account, how, when) and restore
  mappings; admins see the other settings sections too (accounts, tokens, sign-in, the
  cluster, notifications, updates: their differences, secrets masked; the others get their
  number), the request and address of each author (and the audit records' detail), and
  restore CAN buses, as their edits need an admin. A mapping's bootloader is shown to
  operators and admins (secrets masked); viewers see nothing of it — not its fields, and not
  a mapping as changed (nor a version in its history) when only its bootloader changed.
- **Restore and the bootloader** (since 3.9.0): an **admin's** *Restore as it was* of a
  mapping also puts its board settings and default environment back as the version has
  them (type *none* and no default environment too, when the version had none). That part
  is saved to `config.json` at once, in the same change as the mapping (a failed save
  changes nothing), and audited with it (`mapping_restore`: "…, its bootloader too (…;
  saved)"). Its **secrets are never taken from the version**: the current ones stay, and
  those the version had set that are empty now are named (fill them in at mapping →
  **More** → **Edit** → **Bootloader**); a webhook reset whose URLs are not set now comes back as
  *none*. The board settings and the default environment come back **each on its own**:
  board settings this release can't use (a newer release's) stay as they are; the
  default environment is checked as saving it on the form is — its values against its
  profile now, its profile's type against the board the mapping has after the restore —
  and stays as it is when that fails, the notice saying why. A default environment
  naming a profile that no longer exists comes back as it is (a job that uses it says so),
  and the notice names it. An **operator's** restore leaves the bootloader as it is, as
  only admins change it (when an admin's would change nothing, the page says so instead);
  the page says what happens to it before the restore, and what happened after it.
- **REST API** (`change-history` in `features`): `GET /api/v1/config/versions`,
  `GET /api/v1/config/diff?from=<version>&to=<version>`, `POST /api/v1/config/restore`;
  keeping a version (`config-keep`): `PUT` / `DELETE /api/v1/config/versions/<backup>/keep`
  ([REST API](rest-api.md)); the bootloader's part: `change-history-bootloader`.

---

**Next:** [Content alerts](content-alerts.md) · **Related:** [Live and default settings](live-settings.md) · [Configuration & state files](configuration.md)
