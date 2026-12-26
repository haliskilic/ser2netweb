---
title: "Automatic installs, update rings, fleet updates"
description: "Patch releases that install themselves under rules, update rings that let a few nodes go first, and the Fleet updates page for many nodes at once."
---

**🌐 [Türkçe](../tr/kilavuz/fleet-updates.md) · [English](fleet-updates.md)**

# Automatic and fleet updates

Patch releases installed by themselves under rules, nodes that take a release first, and one page for the updates of many nodes.

## Automatic installs

In the mode *Automatic* (Settings → *Updates* → *Mode*; `"mode": "auto"`) ser2netweb
downloads and verifies a new release as *Download* does, and installs it by itself only when
all of this holds:

- it is a **patch release** (3.3.0 → 3.3.1);
- **this node verified it itself**: from GitHub with the attestations of the manifest and of
  this installation's file; from a folder, a web server or another cluster node only when
  this node compared the release with GitHub's itself. A release that rests only on the word
  of the cluster node that relays it (GitHub out of reach here), a folder's release that was
  not compared with GitHub (the comparison unticked) and a *not verified* one are not
  installed by themselves;
- the installation **restarts ser2netweb itself**: the Windows service, the Linux binary of
  `ser2netweb-install.sh` (the latter for a release from a source root's updater trusts:
  GitHub, or what `update-trust.json` lists). pip and a program run by hand download it and
  say *ready to install*: an admin installs it and restarts ser2netweb;
- installing this version never failed here, and the release updates from this version by
  itself (its `min_from`);
- it is **inside the maintenance window**: on the days ticked, from *Starts at* (the
  server's local time) for *Length* minutes; a window that crosses midnight belongs to the
  day it began, and on a day the clock changes it may be an hour shorter or longer. Every
  day for 1440 minutes is any time. Nodes with the same window don't all restart at once:
  each starts up to half the window (at most 30 minutes) into it, always the same for its
  node ID — the time Settings → *Updates* and the banner show is this node's own — and
  nothing starts in the window's last five minutes;
- **nothing runs that it would interrupt** (what *Install* lists: a lent CAN adapter, a
  capture, a replay, a job (a console sequence or file transfer too), a timeline recording,
  a mapping's timed capture, an import that waits; live changes not saved as default don't hold it up: its log line says how many
  the restart drops); else it looks again every five minutes until the window ends, then
  the next window.

It then installs as an admin's *Install* does (the backup, the hand-over, the new version's
check of itself, the rollback), with `auto` as who asked in the audit log (`update_install`).
It tries once per version and window: an installation that could not be handed over (a
staged file that changed after it was verified, say: it is downloaded again) is tried again
in the next window; one
that was rolled back or failed is not tried again by itself (an admin may install it), nor is one
an admin went back from by hand. When root's updater could only not ask its sources at that
moment (no connection, GitHub's limit of requests), nothing failed: the next window tries
again, a rollout may ask for it, and the main ring does not hold it.
Settings → *Updates* and the dashboard's banner say what it waits for and from when.

**Approvals.** A minor or major release, and one that this node did not verify itself, waits
for an admin's approval: the banner and Settings → *Updates* say why (*a minor release*,
*verified only by the cluster node N*, *not verified*, *not compared with GitHub*), with
**Approve for the window** beside *Install* (now). An approved release is installed in the
next window by the rules above (as `auto (approved by <admin>)`; one that is not verified is
downloaded then, and the approval kept in its `staged.json`); **Withdraw the approval** takes
it back. An approval is for one version on this node and for the reasons it was given for: when
another comes to them (a minor release approved while it was verified is *not verified* at a
later check, say), it waits for a new approval. It is kept in `update-state.json` and
the audit log (`update_approve`, `update_unapprove`) and dropped when that version is
installed or the check offers another release. The notification *New ser2netweb release*
and the log say "approval needed" for such a release.

**A node that is switched off at night.** *If this node was off during its window*
(`window.missed`): *wait for the next window* (`wait`, the default), or *install soon after
it starts* (`at-start`): a node that did not run during its last window (or only in its last
five minutes), or slept through it, installs ten minutes after its start, by the same rules,
until the next window begins. One that ran then has missed nothing, also when its mode or
its window was another one.

**Other nodes.** *Let an admin of another node of the LAN cluster have a release installed
here* (`allow_peer_install`, off by default) is for a rollout from the cluster panel. Such a
request names the version and nothing else; it is taken only when signed with the cluster
key (never from a node of 2.8.0 or before), only for the release this node's own check
offers and verified itself, and only on an installation that restarts by itself; it may be a
minor or major release (the audit log has `update_approve` with who asked) and, when that
admin says so, interrupt what runs here. Off: such a request is refused.

**REST.** `GET /api/v1/updates` has `install.auto` (`null` in another mode): its `state`
(`off`, `nothing`, `manual`, `approval-needed`, `waiting-download`, `waiting-window`,
`waiting-busy`, `install`, `installing`, and since 3.5.0 `waiting-ring`: *Update rings*
below), `why`, the `reasons` of an approval (`minor`, `major`, `relay`, `unverified`,
`unchecked`), `approved` (`by`, `at`), the `window` (`in`,
`next_at` when the next one begins, `ends_at`, `missed`, `catching_up`, and `node_at`: from
when this node installs, its own start in the window it is in or the next one, or when it
catches up), `next_try_at` and `ring` (*Update rings* below).
`POST /api/v1/updates/approve` with `{"version": "X.Y.Z"}` (`"approve": false` withdraws it;
an admin token) answers 200 with the status, or 409: `not_auto` (another mode: install it
with `POST /api/v1/updates/install`), `not_found`, `not_needed` (a patch release this node
verified itself), `updates_off`. In `config.json`:

```json
"updates": {"mode": "auto", "allow_peer_install": false,
            "window": {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "02:00",
                       "length_min": 60, "missed": "at-start"}}
```

## Update rings

In a LAN cluster, a few nodes can take a release first and the others wait until it runs
well there. The releases and where they come from stay the same (GitHub, a folder, a web
server, another node); only *when* the mode *Automatic* installs one differs. Settings →
*Updates* → *Update ring* (`updates.ring`, `updates.ring_wait_days`):

- **Early** (`"ring": "early"`): this node takes a release as before — by the rules of
  *Automatic installs* above, or as its admin installs it. Mark a few nodes of the cluster
  early: a test bench, a line that can stop, one of each kind of installation.
- **Main** (`"ring": "main"`, the default): the mode *Automatic* installs a release here by
  itself only when, beside every rule above, its **ring gate** is open:
  - every early-ring node this node heard from in the last 24 hours runs that release (or a
    newer one) well: its check of itself after the update passed (a node updated another
    way — its package manager, Docker, by hand — has no such check), and it has been up for
    half an hour since it last started, so a node that keeps restarting never counts. A
    newer release counts only when that node's installation of this one did not fail;
  - no early-ring node failed to install it or was rolled back from it. Each node tells
    the cluster the releases whose installation failed there (not why), so this is seen
    also when it has gone on to a newer release since, or this node was away meanwhile.
    Such a release is **held**: it is not installed here by itself, and that is remembered
    for that release, also when that node goes silent or leaves the early ring; only a
    later installation of the same release on that node that holds, in whatever ring it is
    then, takes it back. The next release is judged afresh;
  - an early-ring node was seen running it well at all: an early ring this node only hears
    nothing from opens nothing (whoever can block the LAN could open the gate otherwise);
  - no early-ring node it hears from uses a node ID that another node uses too (copies of
    one installation, which the cluster panel points out): their answers can't be told
    apart, so the gate waits and names the ID until each copy has an identity of its own;
  - and *Main ring waits at least* (`ring_wait_days`, 0–60 days, default 0) have passed
    since an early-ring node was first seen running it well — counted by this node, from
    when it first saw that; with no early-ring node to go by, from when this node's check
    found the release.
- An early-ring node not heard from for more than 24 hours is not waited for (it is listed
  as *not heard from*), unless the last time it was heard from it was installing that
  release, or running it with its check of itself still under way: that holds it. One not
  heard from for a week while a release is offered (the time without one does not count) is
  forgotten (what it failed stays remembered, and so does a release
  it went silent installing: that release stays held until that node's own later
  installation of it holds); once every early-ring node is forgotten, the cluster counts as
  having no early ring.
- With no early-ring node and no wait (the default, and every node upgraded from an older
  version) the gate is always open, as before: nothing is held up until an admin marks
  nodes early or sets a wait. A main-ring node in the mode *Automatic* with the LAN cluster
  on does read the other nodes' answers while a release is offered: once an hour (*How the
  nodes know* below).

The gate does not hold up an admin: **Install** installs the release at once, and a rollout
from the cluster panel ([*Updating the cluster*](updates.md#updating-the-cluster)) is not asked either. An **approval**
of a minor or major release (*Approvals* above) does not open it: an approved release
waits for the gate as well, then for the window. In the modes *Notify* and *Download*
nothing is installed by itself; the gate is shown for information.

**What it shows.** The dashboard's banner and Settings → *Updates* say what the main ring
waits for: *This node (main ring) installs ser2netweb X by itself on <date>* (the end of the
wait, or this node's time in the window after it; *once approved, on <date>* for a release
that waits for an admin's approval too), *… once the early ring runs it: A: yes, B: not yet
(runs 3.4.0)*, or *Held: the early-ring node A was rolled back from ser2netweb X* — with
**Install** beside it. The cluster panel's node table has a *Ring* column (early,
main, — for a node before 3.5.0, which has no ring) and lists the early ring's nodes first.
The log says when a release waits for the ring and when its gate opens or holds it; the
audit log has `update_ring_open` and `update_ring_hold` (the mode *Automatic*).

**How the nodes know.** Each node tells the cluster its ring in the answer the cluster panel
already reads (`/api/cluster/local`: the cap `update-rings`, `updates.ring` — also while its
updates are *Off* — and `updates.failed`, the releases whose installation failed there). A
main-ring node reads those answers only while a release is offered (in the mode *Automatic*
also once after each scheduled check, to know the early ring before the next release comes),
and only from nodes whose link is signed with the cluster key; nothing else is asked and nothing leaves the
LAN. In the mode *Automatic* it asks at most every 15 minutes — once an hour while the ring
changes nothing (no wait, no early-ring node known, no failure noted) — and once more just
before it installs a release by itself. In the modes *Notify* and *Download* it asks only
when its dashboard, Settings → *Updates* or the REST API shows the ring, at most every 15
minutes; an early-ring node never asks. It keeps each early-ring node's last answer (its
name, version, install state, last installation, the releases that failed there and when
it was heard from) and, per release, when it found it, when an early-ring node first ran it
well and which ones failed it, in `update-state.json`, so a restart forgets nothing (a time
there later than the clock, after the clock ran ahead, counts as now). A node before 3.5.0 has no ring and does not wait; it ignores the
two settings (its log notes them as unknown) and leaves them out when it saves
`config.json`, which writes them only when they are not the default.

**REST.** `GET /api/v1/updates` has `install.auto.ring` (the mode *Automatic*): `ring`,
`wait_days`, `gate` (`open`, `waiting`, `held`), the release it is about (`version`), `why`,
`ready_at` (when the wait ends or ended), `waiting_for` (the early-ring nodes that don't run
it well yet), `early` (each early-ring node not forgotten: `id`, `node`, `version`, `state` —
`healthy`, `checking`, `installing`, `behind`, `failed`, `rolled-back`, `shared` (its node
ID is used by another node too), `silent` — and `heard_at`),
`held_by` and `hold` (`failed`, `rolled-back`, `silent`); `install.auto.state` is
`waiting-ring` while the gate is not open. The REST API 1.8.0 has the feature
`update-rings`. In `config.json`:

```json
"updates": {"mode": "auto", "ring": "main", "ring_wait_days": 3}
```

## Fleet updates

![Fleet updates](../screenshots/07-fleet.png)

The **Fleet updates** page (the top bar's *Fleet updates*, admins only; `/fleet`) shows, in one
table, this node, the nodes of the LAN cluster (while the cluster is on) and **remote nodes**
added there by their address and a REST API token: what each runs, how it is installed and
whether it updates itself, what its update check found (the release, patch / minor / major,
an approval it waits for, the mode *Automatic*'s state and the ring gate), its update ring,
when it last answered and its state — *reachable*, *unreachable*, *token refused*,
*certificate changed* (or *not confirmed*). Every ser2netweb has the page; there is no
separate program.

**Actions.** Tick nodes, then:

- **Refresh** asks them again;
- **Check now** has each one check for a release (as its own *Check now*: at most once a
  minute);
- **Approve** approves the release each one offers (or the one chosen under *Release*) for
  its maintenance window (the mode *Automatic*: *Approvals* above);
- **Install** installs it on each one now — the release each node offers, or the one chosen
  under *Release* on the nodes that offer it — this node last (it restarts);
- **Roll out** is the cluster panel's rollout ([*Updating the cluster*](updates.md#updating-the-cluster)) over the nodes
  ticked, remote nodes too: one node first, then *nodes at a time*, stopping at the first
  failure; *Also when something runs on a node…* as there.

Each node's result (done, skipped and why, failed and why) stays shown under *Last action*
until the next one, and the audit log has `fleet_check`, `fleet_approve`, `fleet_install`
(who, the release, each node's result), the rollout its `update_rollout_*` records; each
node's own audit log names who asked. *What each node does not take, and why* lists the
rest.

**What each kind of installation can do.** The Windows service and the Linux binary of
`ser2netweb-install.sh` install a release and restart by themselves: *Install* and *Roll out*.
pip / pipx and an exe or binary run by hand install it, then need a restart by hand
(*Install*; a rollout leaves them out). The `.deb` / `.rpm` / AUR packages, Docker,
winget, Scoop, Chocolatey, Homebrew, the snap, a distribution's package and a source checkout
don't install anything themselves: the table shows the **command** to run on that node
(*Installation* → *Command*), and *Install* skips them with it.

**Cluster nodes** are asked with the signed cluster calls, as the cluster panel asks them:
*Install* and *Roll out* only where that node's admin allowed it (*Let an admin of another
node … have a release installed here*, `allow_peer_install`), and *Check now* and *Approve*
on nodes of 3.5.0 or later with the same setting on (an older node: Install and Roll out
only, under the same rule).

**Remote nodes** — a node of another network, or one that is not in this node's cluster —
are asked through their REST API with the token this node keeps for them.

- **Add a node…:** its address (`https://host:port`, the address of its web UI; a path
  when it is behind a reverse proxy), an optional name (else its own), and **May install
  updates** (ticked by default; unticked: *monitor only* — the page shows it and refreshes
  it, nothing else). *Connect* asks it `GET /api/v1/health` (no token) and shows the
  **SHA-256 fingerprint of its certificate**: compare it with Settings → *Admin TLS* on that
  node, which shows it, and tick that it is the node's. Then its token:
  - **paste a token made on that node:** Settings → *REST API token* → *More tokens* there,
    role **Fleet: monitor and update** (or **Fleet: monitor** for a node added monitor
    only);
  - or **create it on the node** (3.5.0 or later; `https://` only — over plain HTTP the
    password would cross the network in clear, so paste a token there): the user name,
    password and two-factor code of a **local admin account** of that node. They go to that
    node once, over the connection its confirmed certificate protects, and are kept nowhere;
    that node makes a
    token with the scopes the boxes ask for (*Fleet: monitor and update* with *May install
    updates*, else *Fleet: monitor*, and **History: read** when ticked — this node then
    shows that node's [traffic history](traffic-history.md#other-nodes-and-all-history) too; one
    token, several scopes; named `fleet-<this node's name>-<6 hex digits>`; a node before
    3.6.0 makes the fleet scope alone, and the page says history needs 3.6 there), applies
    its sign-in limits and records it in its audit log (`api_token_enroll`). A directory
    (LDAP) or SSO account can't make one (a token must not outlive what the directory says
    of the account): paste a token instead. Should the node then not be added (its token
    refused, a certificate changed meanwhile), the page names the token it made, to revoke
    there, and the audit log has `fleet_node_add_failed`.

  The node is added when it answers `GET /api/v1/info` with that token; the audit log has
  `fleet_node_add`. **Remove** forgets the node and its token here (revoke the token on that
  node too).
- **Tokens with a scope** (on the remote node, Settings → *REST API token* → *More tokens*,
  as a role): **Fleet: monitor** reaches `GET /api/v1/info`, `/status`, `/health` and
  `/updates`, nothing else; **Fleet: monitor and update** also `POST /api/v1/updates` (check
  now), `/updates/install` and `/updates/approve`. Every other route of the REST API, the CAN
  stream and the web UI refuse them (403). They install and approve only a release that
  node **verified itself** (from GitHub with the attestations, or a folder's or web server's
  release compared with GitHub's): `approve_unverified` is refused (403), and a release that
  rests on a cluster node's vouch, was not verified or not compared with GitHub is refused
  (409 `not_verified`) — that node's own admin installs or approves it. The same holds for
  *Approve* from another node of the cluster. A full admin token works too, but the page warns
  that it grants far more than it needs; a viewer or operator token is monitor only. A node
  before 3.5.0 has no scopes: give it a viewer token (monitor only) or an admin token
  (monitor and update). **History: read** (3.6.0) adds the traffic history's reading calls;
  a token may have several scopes (the role *Scopes (tick them below)*), and its scopes are
  changed on that node in place by its admin (*Scopes…* on its row; no API token may):
  no new token, nothing to re-add here. The table's *token:* line names them.
- **Certificates.** From the first contact on, this node talks to the remote node only while
  it presents the certificate confirmed then (its fingerprint is kept as `tls_sha256`) — a
  self-signed certificate is fine — or one a CA this system trusts issued for the address's
  host name. Another certificate (a new self-signed one after *Generate*, or another
  server in between) is refused before anything is sent, the token included: the table says
  *certificate changed*, shows the new fingerprint and offers **Confirm this certificate**
  (compare it with that node's Settings → *Admin TLS* first; audited as
  `fleet_node_certificate`).
- **Plain HTTP** (`http://`) is used only for a node added with **I trust this network**
  (`plain_http_trusted`): its token then crosses the network in clear, readable by anyone on
  the way, and the table marks it *HTTP*. Without the tick nothing is sent to it. Turn on
  *Admin TLS* on that node instead where you can.
- **What is sent.** Only to the addresses added (and, for a scan, to the range scanned); a
  direct connection (no proxy of the environment); no redirect is followed (enter the
  address it leads to); every answer is read up to a limit, with short timeouts. The token
  goes only to its own node, as `Authorization: Bearer`.
- **The tokens are kept in `config.json`** (`fleet.nodes[].token`), in plain text: this node
  has to send them. They are never shown again, never in an answer of the REST API, and
  kept by a backup restore unless its accounts and credentials are restored too (as the
  cluster key).

**Scan the network…** looks for nodes on this site's own network: a range of at most 256
addresses (a `/24`, or a `/120` of IPv6) of a private, link-local or loopback network
(10.x, 172.16–31.x, 192.168.x, fd00::/8, …; a public range is refused: add such a node by its
address; an IPv6 link-local one, fe80::, is refused too: its addresses can't be reached
without naming a network interface), on up to four ports (default 8080, 8443, 443). Each
address is asked
`GET /api/v1/health` — no token, no password — over HTTPS, then HTTP, with short timeouts and
at most 32 connections at a time; what answers as ser2netweb is listed with its protocol and
certificate, each with **Add**. It runs only when an admin starts it, never by itself, and
is in the log and the audit log (`fleet_scan`: who, the range, the ports). A node does not
tell its name or version before a token is given: the table shows them once it is added.

**REST** (an admin token; no scope reaches these):

- `GET /api/v1/fleet/nodes` (`?fresh=1`: ask every node now) — each node: `key` (what the
  actions name it by: a node ID, `fleet:<id>` for a remote node), `kind` (`self`, `peer`,
  `remote`), `name`, `addr`, `url`, `version`, `status`, `updates`, `ring`, `can` (each
  action: `""` or why not), for a remote node its `token` (`role`, `scope`, `scopes`,
  `history`: it may read the traffic history there, `full`: what it may do there — never the
  token), `tls`, `fingerprint`, `pinned`, `plain_http`;
- `POST /api/v1/fleet/nodes` `{"url", "token", "name", "may_install", "plain_http_trusted",
  "tls_sha256"}` → 201; 409 `tls_unconfirmed` / `tls_mismatch` (with `tls_sha256`, the
  certificate it presents: confirm it and send it again; not needed for one a trusted CA
  issued for the name), `token_refused`, `not_ser2netweb`, `plain_http`, `exists`; 502
  `unreachable`;
- `DELETE /api/v1/fleet/nodes/{id}`; `POST /api/v1/fleet/nodes/{id}/certificate`
  `{"tls_sha256"}` confirms the certificate it presents now;
- `POST /api/v1/fleet/actions` `{"action": "refresh" | "check" | "approve" | "install" |
  "rollout", "nodes": [keys], "version", "force", "batch", "canary"}` → 202, then
  `GET /api/v1/fleet/actions` (each node's result; the rollout's as
  `GET /api/v1/updates/rollout`);
- on the node a page adds: `POST /api/v1/fleet/enroll` `{"user", "password", "totp",
  "scope", "label"}` (`application/json`; no token) → 201 `{"token", …}`; 401, 403 (not an
  admin), 409 (the name is taken), 429 (the sign-in's limits); 3.6.0 also takes `"scopes"`
  (a list, instead of `"scope"`) and answers `scopes`;
- `GET /api/v1/updates` has `ring` and `ring_wait_days` at the top in every mode, and
  `GET /api/v1/info` this node's `name`, `id` and the calling token's `caller` (`role`,
  `scope`; 3.6.0: `scopes`). The REST API 1.9.0 has the feature `fleet`; 1.10.0
  `history-fleet` (several scopes, `GET /api/v1/scoped-tokens`, the other nodes'
  history).

In `config.json` (written only when there are remote nodes; the tokens with a scope in
`scoped_api_tokens`, written only when there are some):

```json
"fleet": {"nodes": [{"id": "3f1c2a9d8e7b6a50", "name": "line-7",
                     "url": "https://192.168.10.7:8080", "token": "s2n_…",
                     "tls_sha256": "<64 hex digits>", "plain_http_trusted": false,
                     "may_install": true}]}
```

A release before 3.5.0 notes `fleet` and `scoped_api_tokens` as unknown keys at its start
(the Settings page lists them), does not use them and leaves them out when it saves
`config.json`: its page has no remote nodes, and the tokens with a scope stop working there
(they never act with more than their scope); `backups/` keeps the 3.5 file, to restore after
upgrading again.

---

**Next:** [Upgrading](upgrading.md) · **Related:** [Updates](updates.md) · [LAN cluster](cluster.md) · [Configuration & state files](configuration.md)
