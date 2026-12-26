---
title: "Upgrading ser2netweb: what changes, going back"
description: "What an upgrade of ser2netweb 3.x changes: config.json on the first start, REST API compatibility, the web UI, going back one release, mixed-version clusters."
---

**🌐 [Türkçe](../tr/kilavuz/upgrading.md) · [English](upgrading.md)**

# Upgrading

What changes when an older 3.x release is upgraded to the current one, and how to go back.
How a release reaches you and is installed is on [Updates](updates.md); each release's own
notes, with their *Upgrading from …* and *Going back to …* lines, are in the
[changelog](../../CHANGELOG.md). Coming from 2.9.x, the release before the rename to
ser2netweb, start with *Upgrading from 2.9.x* in [Run as a service](service.md#upgrading-from-29x),
[Docker](../DOCKER.md#upgrading-from-29x) or [Windows](../WINDOWS.md#upgrading-from-2x-the-service-called-ser2net).

In short: `config.json` and the data folder are used as they are, the file the older release
wrote stays in `backups/`, the REST API only adds, and the minor release before the current
one still starts on the upgraded files.

## How to upgrade

| Installation | How | More |
|---|---|---|
| Windows service, Linux binary of `ser2netweb-install.sh` | *Install* in the dashboard's banner or in Settings → *Updates*, or `ser2netweb --update`; it restarts by itself and puts the version before back when the new one doesn't run as before | [Updates](updates.md) |
| Windows exe or Linux binary run by hand, pip / pipx | the same, then restart ser2netweb | [Updates](updates.md) |
| `.deb` / `.rpm`, the APT / DNF / zypper repositories | the package manager; a newer package restarts a running service | [Linux package repositories](../PACKAGES.md#updating) |
| winget, Scoop, Chocolatey | the package manager; the Windows service: `--install-service` again | [Windows](../WINDOWS.md#upgrading-the-service) |
| Docker | `docker compose pull && docker compose up -d`; the `/data` volume is used as it is | [Docker](../DOCKER.md) |
| Homebrew, AUR, snap, a distribution's package | its own tool, with the command the update banner shows | [Updates](updates.md) |
| Source checkout | `git pull` (or the new source unpacked over it), then a restart; the first start refreshes `lib/` | [Install & run](install.md#upgrading-a-source-install) |
| LAN cluster | node by node, or from one node with *Update nodes…* | [Updating the cluster](updates.md#updating-the-cluster), [Upgrading a cluster](cluster.md#upgrading-a-cluster) |

Before the restart, save the live changes you want to keep as default
([Live and default settings](live-settings.md)): a restart runs the default settings, and the
update dialog lists the live changes it would drop. To keep a way back, copy the data folder
first ([Going back](#going-back)).

## What the first start changes

Nothing has to be done by hand: a new release reads the `config.json` an older one wrote and
moves what it must, once, at its first start. Every save of `config.json` keeps the file in
`backups/` (since 2.9.0 the newest backup is always the current file), so the file the older
release wrote stays there: Settings → *Configuration backups* lists the backups with the
release that wrote each, to download or restore ([Configuration & state files](configuration.md)).
An update installed from the web UI or with `--update` also keeps `config.json` in `backups/`
before the installer takes over.

Each release's row applies also when you skip it (3.5 to 3.12: every row from 3.6.0 on):

| Release | What its first start changes |
|---|---|
| 3.14.0 | nothing in the data; there is no assistant token until somebody makes one, and every other token goes on only reading at `/mcp` ([AI assistants in a lab](ai-lab.md)). `/assistants` is a page of the web UI now: a *Public URL* whose path starts with it is left out with a note in the log, so choose another path first |
| 3.13.0 | nothing in the data; consoles open with the device's last output, viewers' too (`options.console_replay_kb`: `0` turns it off, [Console](console.md)); each single sign-on account is bound to its person at the provider at the next sign-in ([Single sign-on](../SSO.md)) |
| 3.12.1 | nothing in the data; a note names saved console commands and sequences with doubled braces, which are now sent as typed ([Console](console.md)) |
| 3.12.0 | nothing in the data; every CAN bus on an adapter that confirms each frame sends with *Burst for a lone sender* at 8 ms (`tx.burst_ms`, written at the next save of `config.json`): `0` keeps the earlier scheduling ([CAN bus](../CAN.md)) |
| 3.11.0 | nothing in the configuration or the data |
| 3.10.0 | nothing in the configuration or the data |
| 3.9.0 | nothing at the start; `backups/kept.json` appears once an admin keeps a version in the [change history](change-history.md) |
| 3.8.0 | **every mapping gets its bootloader settings** (`bootenv.boards` in `config.json`): a mapping with a default environment gets that profile's settings, one whose bootloader was used before (snapshots, an unsaved-changes mark, a power-on request, a bootloader job) gets U-Boot with the built-in settings, every other one *none*. `config.json` is saved once (the file before in `backups/`), the start-up log names each mapping that got settings, and the audit record `bootenv_board_migrated` counts them, those set to *none* too; restoring or reloading a 3.7 `config.json` does the same. Check them at mapping → **More** → **Edit** → **Bootloader** ([Bootloader environment](bootloader.md)) |
| 3.7.0 | nothing: Syslog streaming is off until it is turned on |
| 3.6.0 | **the traffic history is on** for every mapping and CAN bus, up to 100 MB each in `data/history/`; an admin sees a notice once on the dashboard, and `config.json` gets a `history` section only when a history setting is changed ([Traffic history](traffic-history.md)). New folders `jobs/`, `bootenv/`, `transfers/`; tokens with a scope get `scopes` next to `scope` |
| 3.5.0 | nothing: every node starts in the main update ring with no wait, as before, and *Fleet updates* is empty until an admin adds a node |
| 3.4.0 | `config.json` keeps its format; a change made from then on is live until it is saved as default. The Linux binary under systemd: run that release's `ser2netweb-install.sh` once, for the updater's units |
| 3.3.0 | the update check is on (mode *Notify*, from GitHub, once a day): Settings → *Updates* → *Mode* → *Off* turns it off ([Updates](updates.md)) |
| 3.2.0 | nothing until a CAN bus is added; a systemd unit copied by hand needs the new one for CAN sockets; a public URL whose path begins with `/can` is reset |
| 3.1.0 | nothing: the new settings are off until they are turned on |

## REST API compatibility

The REST API at `/api/v1` has a version of its own, which within 3.x only grows by its minor
number: a release adds paths, fields and query parameters and removes none, so a client
written for an older release keeps working
([the rule](../../CONTRIBUTING.md#rules-that-keep-upgrades-painless)). `GET /api/v1/info`
tells a client what it may use without parsing the software version: `version`
(ser2netweb's), `api` (the REST API's) and `features` (what it offers beyond 1.0.0; those
also in `preview` work and are tested, and may still change). Ask for a feature, not for a
version:

```bash
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/v1/info
# {"version": "3.13.0", "api": "1.14.0", "features": ["warnings", "changed", …], "preview": ["bootloader-env", "bootloader-board"], …}
```

| Release | REST API | Features it added |
|---|---|---|
| 3.0.x | 1.1.0 | `warnings`, `changed`, `if-match` (the API of 2.9.0) |
| 3.1.x | 1.2.0 | `traces`, `capture`, `pools` |
| 3.2.0 | 1.3.0 | `can`, `can-lend`, `can-record` |
| 3.3.x | 1.6.0 | `updates`, `update-install`, `update-auto`, `update-rollout` |
| 3.4.x | 1.7.0 | `live-settings` |
| 3.5.0 | 1.9.0 | `update-rings`, `fleet` |
| 3.6.x, 3.7.x | 1.10.0 | `traffic-history`, `history-replay`, `history-archive`, `history-fleet`, `change-history`, `content-alerts`, `console-sequences`, `bootloader-env` (preview) |
| 3.8.0 | 1.11.0 | `bootloader-board` (preview) |
| 3.9.0 to 3.11.0 | 1.12.0 | `change-history-bootloader`, `import-bootloader`, `config-keep` |
| 3.12.x | 1.13.0 | `can-send-batch` |
| 3.13.0 | 1.14.0 | `exchange`, `lines`, `break`, `console-replay`, `history-marks`, `mcp`, `mqtt-ha-discovery`, `local-echo`, `modbus-holdoff`, `modbus-urgent`, `modbus-rtu-clients`, `modbus-cache`, `modbus-stats` |
| 3.14.0 | 1.15.0 | `assistant-tokens`, `assistants`, `mcp-act` |

### Measured: a 3.6.1 client against 3.10.0

A test client written for 3.6.1 sent the same 322 requests to 3.6.1 and to 3.10.0 (REST API
1.12.0, as in 3.11.0): 209 of the 222 operations of 3.6.1's OpenAPI description — all but
those that need a release to install, a remote node, a device that answers a file transfer
or a U-Boot board — with tokens of every role, scoped, wrong and expired tokens, and requests
meant to fail. Every answer had the same status code and the same JSON keys, error answers
and refused tokens included, apart from values that differ from one run to the next (times,
counters); 3.10.0 only added keys (such as `kept` in `GET /config/versions` or `bootloader`
in an import's rows). The only answers that changed are the bootloader jobs below.

### Bootloader jobs need the mapping's bootloader (3.8.0)

Since 3.8.0 every mapping has bootloader settings of its own, and a mapping whose bootloader
is *none* refuses every bootloader job: `GET /api/v1/mappings/{id}/bootenv`,
`…/bootenv/{name}`, `…/bootenv/vars/{name}`, `POST …/bootenv/pull` and the other jobs answer
`409` with `{"error": "no_bootloader", "detail": "this mapping has no bootloader configured"}`
where 3.7 started a job (`202`). The upgrade gives settings to every mapping that had a
default environment or whose bootloader was used before (above), so a script goes on working
on the boards it used. A mapping a script reaches for the first time needs a bootloader
first: an admin chooses it at mapping → **More** → **Edit** → **Bootloader**, or with an
admin token:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"type": "uboot"}' http://127.0.0.1:8080/api/v1/mappings/<id>/bootloader
```

A default environment set on such a mapping (`PUT /api/v1/mappings/{id}/bootenv/default`)
is stored, but gives it no bootloader. The bootloader environment is a preview (`preview` in
`GET /api/v1/info`): [Bootloader environment](bootloader.md).

### Scripts written for 3.3 or older

Since 3.4.0 a change of a mapping or a CAN bus through the REST API is *live*: it runs at
once, and the next start runs the default in `config.json` again unless the change is saved
as default — `POST /api/v1/mappings/{id}/save-default`, `POST /api/v1/can/buses/{id}/save-default`,
or `POST /api/v1/live-changes/save-default` for several. The requests and answers are
otherwise those of 3.3. Since 3.4.1 a start or stop no longer answers with `warning`, which
could not happen any more. [Live and default settings](live-settings.md).

## What you will notice in the web UI

- **3.4:** *Live change* and *Added live* marks on the rows, *Save as default* and *Back to
  default* per row and in a banner above the lists.
- **3.6:** **History** on a mapping's row and in the top bar, a **History** tab on a CAN bus's
  page; Settings → *Traffic history*.
- **3.8:** the row's *Monitor* is **Console**, its *Log* and *Trace* buttons are tabs of
  **History** (*Traffic history*, *Log*, *Trace files*), and the top bar's *History* is **All
  history**. The **Bootloader** page is gone: the profiles and the reset queue are under
  Settings → *Bootloader profiles*, a board's snapshots and jobs in its console's
  *Bootloader…* pane, a mapping's own settings at **Edit** → **Bootloader**.
- **3.10:** a new look (larger text, state chips with a symbol and a word, red danger
  buttons), a summary strip above the mappings, and on each row *Start/Stop*, *Console*,
  *History* and a **More** menu (*Restart*, *Bootloader*, *Edit*, *Copy*, *Save as default* /
  *Back to default*, *Delete*). The mapping form shows the essentials first and folds the
  other settings into sections; the LAN cluster panel folds away; a dashboard left open
  across an upgrade reloads itself.
- **3.11:** the CAN bus form is laid out like the mapping form (sections, "N changed", a bar
  at the bottom), the CAN buses' list and the cluster panel's peer rows have the **More**
  menu, and Settings has an index of its sections (*On this page* in a narrow window).

## Going back

**The rule:** the minor release before the current one starts on the files the current one
wrote. It reports the settings it doesn't know at its start (in the log and in Settings), runs
without them and leaves them out at its first save of `config.json`; the newer file stays in
`backups/`, to restore under Settings → *Configuration backups* after upgrading again. What
each step back loses (the changelog's *Going back* lines and the settings each release added):

| Going back | What is lost |
|---|---|
| 3.14 → 3.13 | the assistant tokens: 3.13 ignores them, so they stop working there, and drops them when it writes `config.json` (maybe at its first start), with their switch, the pause of all assistants and the lines kept off; the days after which an LDAP or SSO account's access tokens rest (`personal_token_idle_days`): they work there again |
| 3.13 → 3.12 | the settings of 3.13: e-mail goes back to the stored SMTP server, and single sign-on admits everyone the groups and the default role allow and forgets whose account is whose; sequences with a DTR / RTS step or a BREAK length stay in the library but can't run. Switch *Announce to Home Assistant* off first, or its entities stay there |
| 3.12 → 3.11 | the CAN buses' *Burst for a lone sender* (`tx.burst_ms`): 3.11 sends with the window alone, and the next 3.12 start sets 8 ms again unless the newer file is restored; the REST sends' batches, kept only in memory |
| 3.11 → 3.10 | nothing |
| 3.10 → 3.9 | nothing (the cluster panel's folded state is kept in the browser) |
| 3.9 → 3.8 or 3.7.2 | the marks of the kept versions: `backups/kept.json` is ignored, so a kept backup is pruned like any other (copy the ones you need out of `backups/` first); a 3.9 export is imported without its bootloaders |
| 3.8 → 3.7.2 | the mappings' bootloader settings: 3.7.2 runs from the profiles' own and drops them at its first save; the next 3.8 start makes them again from the profiles, so what was changed since is gone |
| 3.7 → 3.6 | the Syslog settings (`syslog`) |
| 3.6 → 3.5 or older | at the first save: the `history` settings, the console's saved commands (`console_library`), the bootloader profiles with the mappings' default environments (`bootenv`) and the mappings' content alert rules, while `data/history/` stays; tokens with *History: read* or *Bootloader: apply* (`bootenv-apply`) stop working there, and a token with several scopes keeps only its fleet scope (one without a fleet scope stops working). Back on 3.6 every line records again with the default size, also one an admin had turned off |
| 3.5 → 3.4 or older | the update ring's settings, the remote nodes of *Fleet updates* and the tokens with a scope, which stop working there |
| 3.4 → 3.3 or older | the switch for the accounts' access tokens: they work there again |
| 3.3 → 3.2 | the update settings (`updates`) |
| 3.2 → 3.1 | the CAN buses, the accounts' access tokens and the two CAN notification events |
| 3.1 → 3.0 | the settings of 3.1 (pulsed coils stay on, no safe value is written, a running timed recording stops); delete `cert-notices.json` from the data folder first |

**Further back** the losses add up, step by step. Stop ser2netweb and copy the data folder
before installing the older release, and put that copy back if the older release is not
enough. Before 2.9.0 the newest backup is not always the current file (2.7.x keeps none),
and 2.8.1 and older can't read the password hashes of 2.9: what they need is under *Going back to an older version* in
[Configuration & state files](configuration.md) and under *Passwords* in [Security](security.md).
The program file before an update is kept for going back by hand
([Updates](updates.md): `ser2netweb.exe.previous`, `ser2netweb.previous`, pip's copy in
`updates/previous/`).

## A cluster with mixed versions

Nodes of different versions keep working together while a cluster is upgraded node by node
([Upgrading a cluster](cluster.md#upgrading-a-cluster)):

- **The dashboard** tags a peer that runs an older or a newer version, and a banner lists the
  versions while they differ.
- **Editing another node's mapping:** the editing node uses its own form; for an older peer
  it leaves out the settings that peer doesn't keep, and a newer node keeps what an older
  node's form can't send. 3.10 changed the mapping form's layout, not its fields, so older
  peers still edit mappings on it. A change, start or stop from a node before 3.4.0 is live
  on a newer node, and lost at that node's restart unless it is saved as default there.
- **Traffic history across nodes** needs 3.6 or later on the other node (*History needs 3.6
  on …*).
- **Updates:** each node checks for itself. *Update nodes…* installs a release on the nodes
  of 3.3.0 or later whose admin allowed it (`allow_peer_install`) and whose installation
  restarts by itself (the Windows service, the Linux binary of `ser2netweb-install.sh`), the
  node it is started on last ([Updating the cluster](updates.md#updating-the-cluster)). Nodes
  before 3.5.0 have no update ring and don't wait for one; *Fleet updates* offers them
  *Install* and *Roll out* only ([Automatic and fleet updates](fleet-updates.md)).

---

**Next:** [Configuration & state files](configuration.md) · **Related:** [Updates](updates.md) · [LAN cluster](cluster.md) · [REST API](rest-api.md)
