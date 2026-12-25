---
title: "LAN cluster: signed requests, upgrades"
description: "How the nodes of a ser2netweb LAN cluster trust each other (a shared key, signed requests and replies) and how a cluster is upgraded node by node."
---

**🌐 [Türkçe](../tr/kilavuz/cluster.md) · [English](cluster.md)**

# LAN cluster

How the nodes of a LAN cluster trust each other, and how a cluster is upgraded.

- **Signed requests:** every request between nodes is signed with (a key derived from)
  the cluster key — method, path, body, both nodes' ids, a time and a one-time nonce —
  and so is every reply. Between such nodes the key itself is never sent, a captured
  request can't be sent again (to that node or another), and a reply can't be altered. The nodes' clocks need not
  agree: a node learns each peer's clock from its signed beacons and replies. Refused
  requests are logged once per address and change (`cluster: refused …`) and recorded in the
  audit log (`cluster_auth_failed`).
- **Who acted:** a remote start/stop/restart or edit is recorded in the audit log of both
  nodes: on the node the browser is signed in to under the user's name, and on the node it
  changed as `cluster-peer:NODE/USER` — the sending node's name (its instance name, else its
  host name; without spaces or `/`) and its user, as that node states it in the signed request (a claim of a node with the cluster key, not an
  account of the changed node). A request from a node running 2.8.1 or older stays
  `cluster-peer`.
- **Older nodes (legacy authentication):** nodes running 2.8.0 or older only know the raw
  key, sent in every request. While *Legacy authentication* is ticked (Settings → LAN
  cluster; on by default, so a rolling upgrade doesn't split the fleet) a node accepts it and
  uses it with exactly those nodes: ones whose beacon says they are older (at the address the
  beacon advertises), and manual peers that refuse a signed request the way older releases do
  (never one that has answered a signed request). An older node that advertises no LAN
  address (no default route: its beacon says 127.0.0.1) is only managed from other nodes once
  it is added there as a manual peer; the fleet view says so. The fleet view tags these nodes
  **unsigned key** and lists them in a banner. **Once every node is upgraded, untick it on
  every node.**
- **The key:** anyone on the network can try to guess a weak key offline from the beacons,
  and the key lets a node start, stop and change the mappings of every other node: use at
  least 16 random characters (*Generate a new key and save* makes one, shown once). The
  Settings page never shows the stored key; a blank field keeps it.
- **Changing the key:** *planned* — on each node enter the new key (or generate it on one and
  copy it) with *keep accepting the current one for 7 days* ticked; nodes not changed yet keep
  working, and the fleet view tags them **previous key**. When every node has it, tick *Stop
  accepting the previous key now* on each. One earlier key is kept: change it again before any
  other node was seen with the new one (it was not copied, a double click) and the key the
  other nodes still have stays accepted, not the one replaced. *Leaked* — untick *keep accepting*, so the old key is
  refused at once, and change it on every node; until then the fleet view shows **cluster key
  rejected** for the nodes not changed yet, and a banner lists the nodes that broadcast with a
  different key. *Find other nodes automatically (UDP broadcast)* can be switched off where
  only manual peers are used.

## Upgrading a cluster

- **Upgrade every node, then edit across nodes.** A node edits another node's mapping with
  its own form, so a setting one of the two versions doesn't have can't be edited that way.
  From 2.9.0 on the fleet view tags a peer running an **older version** or a **newer
  version**, a banner lists the versions while they differ, the edit form of such a peer says
  so and leaves out the settings an older peer doesn't keep, and a peer is offered only what
  its version can do (before 2.6.0: view only; 2.6.0: start, stop and restart, no edit;
  before 3.4.0: no live and default settings, its changes are saved at once and it gets no
  *Save as default* or *Back to default*).
- **A node before 3.4.0 editing a 3.4 node:** its remote edit, start, stop or restart of a
  3.4 node's mapping is live on that node: the older node says "saved", but the change is
  lost when the 3.4 node restarts unless someone saves it as default there (its dashboard,
  or the fleet view of a 3.4 node). Upgrade the older nodes first.
- **Edits from older nodes:** a 2.9.0 node keeps every setting an older node's form can't
  send, for example the MQTT client ID (no field before 2.9.0), the USB identity and the
  Modbus points' `writable` (before 2.8.0), RS-485 (2.6.1 / 2.6.2), and this release's
  settings (the no-data alarm, MQTT TLS, the points' options, the unit map …). Editing an older node, it sends that node's own
  trace path back unchanged and the settings its form leaves out for a Modbus gateway
  (banner, close-on string, client buffer).
- **Released versions don't change:** an edit **from** a node before 2.9.0 **to** another
  node before 2.9.0 loses what it always lost (every such edit clears the MQTT client ID; a
  2.7 node's edit clears the `writable` flags of a 2.8 node's Modbus points). Upgrade those
  nodes first, or edit their mappings on the node itself until then.
- **Order:** upgrade the nodes one at a time; with *Legacy authentication* on (the default)
  nodes running 2.8.0 or older keep working until the last one is upgraded; then untick it on
  every node (see LAN cluster above).

---

**Next:** [Run as a service](service.md) · **Related:** [Security](security.md) · [Updates](updates.md) · [Automatic and fleet updates](fleet-updates.md)
