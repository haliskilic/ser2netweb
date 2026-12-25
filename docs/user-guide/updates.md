---
title: "Updates: release check and one-click installs"
description: "ser2netweb checks for new releases, tells its admins and installs one on a click where it can, verified against GitHub; cluster nodes and the Linux binary."
---

**🌐 [Türkçe](../tr/kilavuz/updates.md) · [English](updates.md)**

# Updates

How ser2netweb finds a new release, tells its admins and installs it. [Automatic installs, update rings and fleet updates](fleet-updates.md) have a page of their own.

ser2netweb looks for a new release by itself (Settings → *Updates*; `updates` in
`config.json`) and tells its admins: a banner on the dashboard with the version, a link to
its release notes and **Install** where this copy can install the release by itself, else
how to update this kind of installation; the same in Settings → *Updates*,
`GET /api/v1/updates` and, as the optional notification *New ser2netweb release*
(`update_available`), once per release. Nothing is installed without an admin's click or
command, and in the mode *Notify* nothing is downloaded before that (see *Installing a
release* below); only the mode *Automatic* installs a patch release by itself, in the
maintenance window ([*Automatic installs*](fleet-updates.md#automatic-installs)). The first start of a newer version sends
the optional *ser2netweb updated* (`update_installed`).

**When and what.** The default mode, *Notify*, checks 15 to 45 minutes after a start and
then once every 24 hours (*Check every*, 1–168 hours, plus up to an hour at random, so many
nodes don't ask at once), also across restarts (the next time is kept in
`update-state.json`). *Check now* (Settings, `POST /api/v1/updates` with an admin token,
at most once a minute) checks at once; `ser2netweb --check-update` checks from the command
line (exit 0: up to date, 2: a newer release, 1: the check failed or the release was
refused), also while the mode is *Off* and while ser2netweb runs. A check asks GitHub's API
for the latest release with `User-Agent: ser2netweb` and the previous answer's ETag, and
nothing about this installation; GitHub's limit of 60 API requests an hour per address is
respected (a check that hit it waits until GitHub's time). A release found stays offered
while a later check does not reach the source that has it. When the sources or the
comparison with GitHub are changed, what was found and downloaded by the settings before is
no longer offered or installed, and the sources are asked again within seconds. [PRIVACY.md](../PRIVACY.md#what-leaves-the-host)
lists exactly what is sent. *Off* (`"updates": {"mode": "off"}`): nothing is checked, nothing
sent, no file written. Never offered: a pre-release, a version that is not newer.

**Is it the real release?** ser2netweb has no signing key of its own; a release is trusted
through GitHub. Every release has `update-manifest.json` (each installable file's name, size
and SHA-256), which must agree with the release's `SHA256SUMS` and with the SHA-256 GitHub's
API lists for each file, and GitHub must have an attestation that `release.yml` built the
manifest for that tag (`gh attestation verify update-manifest.json -R haliskilic/ser2netweb`
checks the same, signatures included). A release whose files don't agree is *refused*:
shown as such, logged as a warning, never offered. One whose attestation is missing or names
another workflow is *not verified* (shown with the reason); when GitHub's API can't be
asked, the check says so and goes on. The patch / minor / major kind comes from the version
(3.2.0 → 3.2.1 a patch, → 3.3.0 a minor, → 4.0.0 a major release).

**Sources** (*Sources*, one per line, asked in that order; the first that answers wins):
- `github` — GitHub's releases (the default);
- `folder <path>` — a folder that holds a release: a network share (`\\server\share\ser2netweb`,
  `/mnt/share/ser2netweb`) for machines without internet access. Fill it on a machine that
  has it, with `ser2netweb --make-update-mirror DIR` (the latest release, or `--version X`):
  it downloads the manifest, `SHA256SUMS` and every installable file, checks the manifest
  against both and GitHub's attestations of each file, each file's size and SHA-256, keeps
  what is there already and removes the files of the release it replaces (nothing else in
  the folder). The new files get their names only once all of them are there (until then
  they are `<name>.new`), the manifest last: the folder stays the release it was while it is
  filled, also when that breaks off, and the next run goes on from there. Run it again for
  the next release (a scheduled task or a cron job);
- `url <address>` — the same files on a web server (`https://mirror.lan/ser2netweb/`);
- `peer <node>` — another node of the LAN cluster (its ID or its name) that relays a
  release it verified (*From another cluster node* below).

A folder's or web server's files are compared with GitHub's manifest of the same release
while *Compare a folder's or web server's files with GitHub's release* is ticked (the
default): another one refuses them, GitHub out of reach leaves them *not verified* (an admin
decides). Untick it on a network without internet access: the folder is then trusted as
configured and nothing is sent to GitHub. The *Maintenance window* (days, start, length) is
when the mode *Automatic* installs a release ([*Automatic installs*](fleet-updates.md#automatic-installs)).

**From another cluster node.** In a LAN cluster (Settings → *LAN cluster*, the same key on
every node), a node whose *Mode* is *Download* or *Automatic* and that reaches GitHub, a folder or a web
server relays what it verified to the other nodes, so that machines without internet access,
or that should not each go to GitHub, update from it. Once its check has found a release, it
also downloads the files its peers need — each node tells the cluster which file of a
release its installation takes and whether it installs updates by itself — checks each
against the release's manifest (from GitHub with its attestation, as its own file) and keeps
them in `updates/relay/<version>/` in its data folder: only the newest release, at most
1 GiB, removed when a newer one comes, when the mode is neither *Download* nor *Automatic*
any more or the cluster is off. On the other nodes, set the source `peer <node>` (the relaying node's ID from Settings →
*LAN cluster*, or its name). Their check asks that node for the release's manifest and
`SHA256SUMS`, and the file is downloaded from it and kept only with the manifest's size and
SHA-256. While GitHub can be reached and the comparison is ticked, the manifest must be
GitHub's, as for a folder. When GitHub can't be reached, the relaying node vouches for the
release — it took it from GitHub with its attestations, or compared a folder's with GitHub's
— and it counts as verified; a node that did not compare it (a folder with the comparison
unticked) leaves it *not verified*, for an admin's approval. Only nodes with the cluster key
can ask (their requests and the answers are signed with it); a sign-in or an API token gets
nothing. A node that asks before the relaying one has its file is told so; the relaying node
fetches it then, and the asking node checks again five minutes later (six times at most,
then as *Check every* says). A relaying node that has nothing to relay because it is up to
date itself counts as an answer: the asking node is up to date too, unless another of its
sources has a newer release. **The Linux binary
under systemd** does not take a release from another node on its word: root's installer
installs it only when one of the sources it trusts (GitHub, unless
`/etc/ser2netweb/update-trust.json` names others) has the same release, and checks the file
from the node against that source's manifest; Settings → *Updates* says so.

**Installing a release.** Where the installation can replace its own program, an admin
installs the release the check found with one click: *Install X.Y.Z…* in the dashboard's
banner or in Settings → *Updates*, `POST /api/v1/updates/install` with an admin token, or
`ser2netweb --update` on the command line.

| Installation | What installs the release | Restart |
|---|---|---|
| Windows service (`--install-service` from the exe) | the new exe as the service's installer: it stops the service, replaces the exe and starts it | by itself; the exe before comes back when the new version does not run as before |
| Linux binary with `ser2netweb-install.sh` | root's updater unit, which verifies the release once more from the sources root trusts | by itself; the binary before comes back when the new version does not run as before |
| Windows exe or Linux binary run by hand | the program file is replaced where it is (the one before stays as `<name>.previous`) | restart ser2netweb yourself |
| pip / pipx (a virtual environment, or a user's own packages) | `python -m pip install --upgrade <the verified wheel>` with the Python that runs ser2netweb; pip takes dependencies that changed from the index it is configured with | restart ser2netweb yourself; the version before is installed again when the new version does not run as before (it runs from the next restart) |
| everything else (`.deb` / `.rpm`, AUR, winget, Scoop, Chocolatey, Homebrew, snap, Docker, a distribution's package, a source checkout) | not ser2netweb: its own tool, with the command the banner shows (*Updating by hand* below) | |

Where one of the first four can't do it now (no pip, a Python the system manages or a
`--target` folder, a program folder the account can't write, the updater's units not
installed), the page says why and shows the command instead. What happens after the click:

1. **The step before.** The page lists what an installation would interrupt: a CAN bus's
   adapter lent out over USB/IP, a running capture, replay, test job or timeline recording,
   a mapping's timed capture, a console sequence or file transfer (not a command that only
   repeats), a bootloader job, an uploaded mappings import that waits to be confirmed, the
   live changes not saved as default (the restart drops them). It goes on only with
   *Install anyway* (`"force": true`). It also says how many clients will be disconnected.
2. **Download and verification.** This installation's file of the release goes to
   `updates/staged/<version>/` in the data folder (in the mode *Download* it is there
   already): written under a temporary name and kept only with the size and SHA-256 the
   manifest gives. The sources are asked again at that moment, so what is installed is
   what they have now. From GitHub, the attestations of the manifest *and* of that file are
   required: one that is missing or names another workflow or tag refuses the release, and
   an API that can't be asked (out of reach, its rate limit) means "try again later", never
   "fine". A folder's, web server's or cluster node's release that could not be compared
   with GitHub (*not verified*) is installed only after an admin ticks the approval for that
   version
   (`"approve_unverified": true`); who approved it is kept in `staged.json` and in the audit
   log (`update_approve`).
3. **The hand-over.** `config.json` is kept in `backups/`, the mappings that run and the CAN
   buses that are up are noted, the audit log gets `update_install` (who, from which version
   to which), and the installer takes over. One update at a time.
4. **The new version checks itself.** At its first start it waits, at most 90 seconds, until
   the mappings and CAN buses that ran before run again and its admin UI listens, and
   reports that. A service's installer waits 120 seconds for the report: without it, or with
   "not as before", it puts the version before back and starts it (*rolled back*); a pip /
   pipx installation's new version installs the version before again itself (*pip / pipx:
   the way back* below). The page, which keeps asking while the installation runs, then
   shows *Updated to X.Y.Z* or why not, and so does the dashboard for a day; the
   notifications are *ser2netweb updated*
   (`update_installed`) and *Update failed* (`update_failed`, with the reason), the audit
   log has `update_installed` or `update_failed`.

Never installed: the version that runs or an older one, a pre-release, a release whose
files don't agree, another version than the one the check offers, a release that says it
does not update from this version by itself. A version whose installation failed is not
downloaded again by itself; an admin can try it again, and the next release is treated like
any other.

**Modes.** *Notify* (the default): check and tell; a release is downloaded when an admin
installs it. *Download*: also download and verify a release as soon as it is found, where
the installation can install it, so that installing it later takes a moment and no network.
*Automatic*: as *Download*, and a patch release this node verified itself is installed by
itself in the maintenance window; a minor or major release waits for an admin's approval
([*Automatic installs*](fleet-updates.md#automatic-installs)). *Off*: nothing.

**REST.** `GET /api/v1/updates` has `install`: `available` (and `why` not), `kind`,
`restarts`, the `state` (`idle`, `downloading`, `staged`, `installing`, `waiting-restart`,
`installed`, `failed`, `rolled-back`) with its `version`, `detail` and `progress`, what is
`staged`, and the `last` installation. This answer is for any token, so it names no folder,
address or other path: `…` stands in their place (Settings → *Updates* and `all.log` have
them; only the commands of `how`, how to update by hand, are whole for an admin token and
one with a Fleet scope). `POST /api/v1/updates/install` with `{"version": "X.Y.Z"}` (and `"force"`,
`"approve_unverified"`, and since 3.12.1 `"drop_live"`: live changes not saved as default
don't hold it up; an admin token) answers 202 once the installation has started, or
409: `busy` (one is under way, or `busy` lists what it would interrupt), `not_found` (not
the release that is offered), `not_installable` (`detail` says why), `approval_needed`,
`updates_off`. The REST API has this since 1.6.0 (features `update-install` and
`update-auto`; `install.auto` and `POST /api/v1/updates/approve`: [*Automatic
installs*](fleet-updates.md#automatic-installs)).

**Command line.** `ser2netweb --update` checks, downloads, verifies and installs with the
same rules, also while the mode is *Off* and while ser2netweb runs. It asks before it
installs (`--yes`: without asking); `--version X.Y.Z` installs only that release;
`--from DIR` takes the release from a folder (a mirror on a USB stick), whatever
`config.json`'s sources are. A release that could not be verified is installed only when its
version is typed at the question, or with `--yes --version X.Y.Z`. An installer that restarts
ser2netweb is waited for and its outcome printed; exit code 0: installed, or nothing newer;
1: not installed. The command does not know what runs: a ser2netweb that runs with that data
folder shows the update as being installed within seconds, notes in it which mappings and
CAN buses run (for the new version's check of itself) and reports how it ended; without one,
the new version's check of itself is that it starts. For the Windows service, run the
service's exe from an elevated prompt with the service's data folder (`--data-dir`); for the
Linux binary of
`ser2netweb-install.sh`, `sudo ser2netweb --update` hands the release to root's updater.

**Updating by hand** (what the banner shows where ser2netweb does not install the release
itself; `ser2netweb --about` names the kind):

| Installation | Update |
|---|---|
| Windows exe, run by hand | download `ser2netweb-windows-x64.exe`, check it against `SHA256SUMS`, replace the exe |
| Windows service | the new exe, from an elevated prompt: `ser2netweb-windows-x64.exe --install-service` (in place, the data stays) |
| Linux binary with `ser2netweb-install.sh` | the new binary, unit, script and `SHA256SUMS` in one folder, then `sudo sh ser2netweb-install.sh` |
| Linux binary by hand | replace the binary, restart |
| `.deb` / `.rpm` from the repository | `sudo apt update && sudo apt install --only-upgrade ser2netweb`, `sudo dnf upgrade ser2netweb`, `sudo zypper update ser2netweb` |
| `.deb` / `.rpm` from its file | `sudo apt install ./ser2netweb_X.Y.Z_amd64.deb`, `sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm` |
| AUR | `yay -Syu ser2netweb-bin`, then `sudo systemctl try-restart ser2netweb` |
| pip / pipx | `pipx upgrade ser2netweb` or `python -m pip install --upgrade ser2netweb`, then a restart |
| Homebrew | `brew upgrade ser2netweb && brew services restart ser2netweb` |
| Snap | updates itself; now: `sudo snap refresh ser2netweb` |
| winget / Scoop / Chocolatey | `winget upgrade haliskilic.ser2netweb`, `scoop update ser2netweb`, `choco upgrade ser2netweb` (a service: `--install-service` again) |
| a distribution's package | the distribution's package manager (its version may come later) |
| Docker | `docker compose pull && docker compose up -d` |
| source checkout | `git pull` (or the new source unpacked over it), then a restart |

**Windows: when the exe installs the update itself.** A service can't replace the exe it
runs, so it starts the downloaded exe as its installer
(`<data>\updates\staged\<version>\ser2netweb-windows-x64.exe --apply-update`), which goes on
when the service stops. That process checks the file against the release's manifest and
`SHA256SUMS` once more, and refuses: a place an account other than SYSTEM and Administrators
can change (the data folder, a folder above it that such an account could rename,
`%ProgramFiles%\ser2netweb`), a version that is not newer than the installed one, a second
update while one runs. Then it stops the service, puts the new exe in place of
`%ProgramFiles%\ser2netweb\ser2netweb.exe` (a named service: `<name>.exe`), starts the
service and waits up to two minutes for the new version to say that it runs as before. When
the new version does not start, reports a problem or says nothing, the exe it replaced is put
back and started again (*rolled back*). Each step is in `<data>\updates\update.log`. After an
update that went well the replaced exe stays as `ser2netweb.exe.previous` until the next
update has succeeded; to go back to it by hand, from an elevated prompt:

```
sc stop ser2netweb
move /y "%ProgramFiles%\ser2netweb\ser2netweb.exe.previous" "%ProgramFiles%\ser2netweb\ser2netweb.exe"
sc start ser2netweb
```

(the `move` once `sc query ser2netweb` says STOPPED; what an older version does with a newer
`config.json`: *Going back to an older version* in
[Configuration & state files](configuration.md)). An exe run by hand replaces its
own file when its folder can be written: the running exe is renamed to
`ser2netweb.exe.previous`, the new one takes its name, and ser2netweb runs on as the old
version until it is restarted; to go back, stop it and give the two files their names back.
The Linux binary run by hand does the same with `ser2netweb.previous`. Leave that file there
until the restart (the running program still reads from it); another release is installed
only after it.

**Going back by hand and the mode Automatic.** A release that was installed here is not
installed by itself again once an older version runs in its place: the mode *Automatic* says
so, and waits for an admin's *Install* or the next release.

**pip / pipx: the way back.** Before pip replaces it, the version that runs is kept as a
wheel in `updates/previous/` in the data folder, made of its own files as pip installed
them (each one checked against the SHA-256 pip noted for it; nothing is downloaded for it).
That folder and what is in it are never used through a link, and only when they are the
account's own and nobody else can write them; `ser2netweb --update` run as root writes them
as the data folder's owner. What pip installs, the release as the copy, is a private copy
of the file, checked against its SHA-256 first.
When the new version, at its start after the update, does not run as the one before did
(its check of itself, step 4 above), it installs that copy again
(`python -m pip install --force-reinstall --no-deps --no-index`), says so (*rolled back*,
`update_failed`) and runs on until it is restarted: the version before runs from the next
restart. Each start of the new version is counted as soon as its configuration is read,
before its mappings and CAN buses start; the third start after two that did not finish that
check (they stopped or crashed within their first 90 seconds) installs the copy again right
there, before anything runs, and goes on as above. A check that went well is never undone
by the count. The dependencies pip changed for the new version stay as they are.
The copy stays until the next update; to go back to it by hand, with ser2netweb stopped:
`python -m pip install --force-reinstall --no-deps <data folder>/updates/previous/ser2netweb-<version>-py3-none-any.whl`.
Where the copy can't be made (a file of the package was changed after pip installed it),
the update goes on without that way back, and the log says so before pip runs. A new
version that fails before its start is counted (while it loads its configuration, or before
that), or hangs, does not go back by itself: use that command.

**A cluster:** the dashboard's cluster panel lists each node's version, its update ring and
what its update check found (nodes before 3.3.0: a dash); each node checks for itself, from
its own sources (another node among them: *From another cluster node* above). An admin can
have a release installed on several nodes from one of them: *Updating the cluster* below;
a few nodes can take each release first, the others installing it by themselves only once
it runs well there: [*Update rings*](fleet-updates.md#update-rings).

## Updating the cluster

From one node, an admin has a release installed on other nodes of the LAN cluster, one
after another: the dashboard's cluster panel → *Update nodes…* (it is there when a node can
take a release), or `POST /api/v1/updates/rollout`. Each node still decides for itself and
installs only what its own update check offers and verified itself.

- **Which nodes.** A node can be updated from another when it is online and its link to
  this node is signed (not a node running 2.8.0 or older), it runs 3.3.0 or newer with its
  updates not *Off*, its installation installs a release and restarts by itself (the Windows
  service, the Linux binary of `ser2netweb-install.sh`), it runs an older version — and its
  own admin allows it: `"allow_peer_install": true` in its `updates` (Settings → *Updates*
  on that node; off by default). This node takes part without that setting (its admin starts
  the rollout) when its own check offers the release. The form says why each other node
  can't.
- **What a node accepts.** A request signed with the cluster key that names the version, the
  rollout and who asked on which node; nothing else (no source, file, path or hash). A node
  whose check does not offer that version yet checks once. It installs the release only when
  it verified it itself (GitHub's attestations, or a folder's or web server's files compared
  with GitHub's): one only another node vouched for, one that could not be verified and one
  trusted as configured wait for that node's own admin, and a pre-release, the same or an
  older version, or a version whose installation failed there before is never installed. A
  minor or major release is installed — the rollout is the admin's approval — and that
  node's audit log says so (`update_approve`); its `update_install` names who asked
  (`USER@NODE (rollout ID)`).
- **The order.** The node chosen as *First* (else the first one) is updated alone; once it
  runs the new version and its check of itself went well, the others follow in the panel's
  order, *Nodes at a time* (1 to 5) together, this node last. When the first node is skipped,
  the next one takes its part: no more than one node is asked at a time until one runs the new
  version. A node where something runs
  that an installation interrupts (a capture, a replay, a lent CAN adapter) is asked again
  every minute for half an hour, then skipped — or updated anyway with *Also when something
  runs*. A node that is offline at its turn, refuses (with its reason) or stays busy is
  *skipped*, which is no failure. One whose answer to the request does not come is looked at
  for a few minutes (for half an hour at most while it downloads a release) and asked again:
  when it took the request, it is waited for like any other. A node whose update fails, is
  rolled back or says nothing for 20 minutes stops the rollout: no other node is asked, and the optional notification
  *Update failed* (`update_failed`) names it.
- **Progress.** The panel shows each node's state — waiting, asked, installing, installed,
  failed, rolled back, skipped — and why, while the rollout runs and afterwards. *Stop* asks
  no other node; those asked already finish. `updates/rollout.json` in the data folder keeps
  the rollout: when this node restarts — for its own update, which comes last, or for any
  other reason — it goes on, and the last rollout stays shown until the next one. This
  node's audit log has `update_rollout_start` (the version, how many nodes and how many at a
  time, forced or not, then the nodes, as many as fit), `update_rollout_stop` and `update_rollout_end` (how it ended).
- **REST** (an admin token): `GET /api/v1/updates/rollout` (the rollout, or `{"state":
  "none"}`); `POST /api/v1/updates/rollout` with `{"version": "X.Y.Z", "nodes": ["<id>",
  …], "canary": "<id>", "batch": 1, "force": false}` — the nodes' IDs (Settings → *LAN
  cluster* on each; this node's own for itself) —, 202, or 409 `cluster_off`, `busy` (one
  runs), `not_found` (no node's check found that version), `not_eligible` (`nodes`: each
  one's reason); `POST /api/v1/updates/rollout/stop`. In the REST API since 1.6.0
  (feature `update-rollout`).

## Linux binary: the updater

Where `ser2netweb-install.sh` installed the binary, ser2netweb runs unprivileged and its
program, `/usr/local/bin/ser2netweb`, is root's: a root service of its own puts a new release
in place. The script installs two units for it. `ser2netweb-update.path` sees ser2netweb's
request (`updates/request.json` in the data folder) and starts `ser2netweb-update.service`,
which runs the installed binary once, as root, in a sandbox. It believes nothing in the data
folder, which is the service account's: it asks GitHub itself for the release's manifest,
checksums and attestations (of the manifest and of the binary, both required), installs only
a release newer than the one installed, checks the SHA-256 of the staged file while it copies
it, restarts `ser2netweb` (and `ser2netweb-helper` when it runs), and waits two minutes for
the new version's report; without it the binary before is put back and started again.
`journalctl -u ser2netweb-update` tells each step.

- **What it accepts:** GitHub, and what root's `/etc/ser2netweb/update-trust.json` lists
  (owned by root, writable by nobody else; missing: GitHub only).
  `sudo sh ser2netweb-install.sh --update-source /mnt/updates/ser2netweb` (a folder or an
  `https://` address; more than once) writes it:
  ```json
  {"format": 1, "require_github_match": true,
   "sources": [{"kind": "github"}, {"kind": "folder", "path": "/mnt/updates/ser2netweb"}]}
  ```
  A folder or web server is compared with GitHub's release of that version. On a network
  without internet access set `"require_github_match": false`: the folder is then all there
  is to trust, so it must be root's (not the account ser2netweb's, not writable by
  everyone), and a web server `https://`.
- **The binary before** stays as `/usr/local/bin/ser2netweb.previous` until the next update
  that holds. Back by hand: `sudo install -m 0755 /usr/local/bin/ser2netweb.previous
  /usr/local/bin/ser2netweb && sudo systemctl restart ser2netweb` (with the helper:
  `sudo systemctl try-restart ser2netweb-helper`).
- **Stopped halfway:** from the moment it replaces the binary until the update has ended,
  the updater keeps a note of root's next to it (`/usr/local/bin/.ser2netweb.update`). When
  it is killed or the machine goes down in between, `ser2netweb-update.path` starts it again
  for that note, at once or at the next boot, and that run finishes the update before
  anything else: by the new version's report (it restarts ser2netweb and asks for its check
  of itself again where that report is not there), it keeps the new binary or puts the one
  before back; a binary not replaced yet stays as it was. Should the new binary not run here
  at all, the unit has the binary before (`ser2netweb.previous`) finish it, which puts
  itself back and does nothing else (a request waits for the installed binary; nor while
  another update holds the updater's lock). The units of `ser2netweb-install.sh` 3.4.0 or later do that (run the script
  of the release once more for them); with older ones the updater finishes it at the next
  update. Another update
  asked for since means the new binary was never checked: it is kept only when the new
  version itself asked for that update (it ran), else the one before is put back and
  ser2netweb restarted, and that update follows. `ser2netweb-install.sh` waits for an update
  at work (it takes the updater's lock, `/usr/local/bin/.ser2netweb.lock`) and drops such a
  note: the binary it installs takes that update's place.
- **A proxy:** `sudo systemctl edit ser2netweb-update`, then `[Service]` and
  `Environment=HTTPS_PROXY=http://proxy.example:3128`.
- **Off:** `sudo systemctl disable --now ser2netweb-update.path` (on again: `enable --now`),
  or the script's `--no-self-update`. Updates then go through the script, as before.

---

**Next:** [Automatic and fleet updates](fleet-updates.md) · **Related:** [LAN cluster](cluster.md) · [Run as a service](service.md)
