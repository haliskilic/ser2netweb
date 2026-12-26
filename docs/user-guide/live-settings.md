---
title: "Live and default settings"
description: "A change of a mapping or a CAN bus runs at once and stays live until it is saved as default; a restart goes back to the default. How to keep or undo it."
---

**🌐 [Türkçe](../tr/kilavuz/live-settings.md) · [English](live-settings.md)**

# Live and default settings

A change of a mapping or a CAN bus applies at once and is **live**: the mapping form, the CAN
bus form, a running bus's settings panel, start, stop, restart, Copy, Delete, an import, a
cluster node's remote edit and the REST API's POST / PUT / PATCH / DELETE. `config.json`
keeps each mapping's and bus's **default**, what ser2netweb runs after a restart. Until a
change is **saved as default**, a restart (an update's too) goes back to the default. Every
other setting (accounts, tokens, the Settings sections, port pools, …) is saved at once, as
before; `config.json`'s format is unchanged.

- **What shows it:** a row with a live change has a **Live change** badge (**Added live**:
  it exists live only); a mapping or bus deleted live stays in its list as a greyed
  **Deleted live** row, since `config.json` still has it. A banner above the list counts them
  ("3 live changes of the mappings are not saved as default: they are lost when ser2netweb
  restarts") with **Save all as default** and **Back to default**; the dashboard's banner
  also points at the CAN buses' live changes. The mapping form, a CAN bus's form and its page
  show the **Differences from the default** (the setting, its default, its live value; a
  password only as changed).
- **Saving and going back:** per row **Save as default** and **Back to default** (in the
  row's **More** menu: a mapping's, and from 3.11.0 a CAN bus's and a peer's mapping's in
  the fleet view; on the row itself once it is deleted live; each asks first), and in the
  forms **Apply** (live) or **Apply and save as default** (both at once; on a new
  entry's form **Create mapping** / **Create CAN bus** and **Create and save as default**;
  when the save is refused, the change stays live and the notice says why). *Back to
  default* puts the default back and what runs follows at once: a mapping added live is
  deleted, one deleted live comes back, a CAN bus whose adapter settings were set live starts
  afresh with the default ones. Whoever may change a mapping (operators) may save it or put
  it back; a CAN bus's need an admin, as its edits do (its settings panel stays
  operator-when-allowed).
- **Clashes:** what is saved or put back is held to the rules an edit is (ser2netweb's own
  ports, port pools, a serial port another enabled mapping uses, the admin UI's TLS key, MQTT
  client IDs and topics), and what is saved alone has to fit the others' defaults. If mapping A moved live
  to the port mapping B's default still uses, saving A alone is refused, naming B: save B as
  default too, or all of them. Going back is checked against the others' live versions the
  same way.
- **Files:** a live delete keeps the mapping's log and trace files (a CAN bus's folder with
  its databases and replays) until the delete is saved as default, so *Back to default*
  finds them; a mapping or bus that exists live only goes with its files when it is deleted
  or put back to default. A CAN bus's database file detached live stays while the bus's
  default attaches it (`"kept": true` in the REST answer) and goes once neither does. A
  timed capture's end is kept in the default too (it survives a restart as before).
- **Restart, reload, restore, update:** a restart runs the defaults; the live changes it
  drops are named in the log and in the audit log (`live_changes_dropped`). A reload of
  `config.json` (SIGHUP, `--reload`, *Reload config.json*) and a backup restore set new
  defaults: a mapping or bus without a live change runs its new default, one with a live
  change keeps it (and shows it against the new default); a reload whose defaults would clash
  with a live change kept is refused, naming it. An update's *Install* lists the live
  changes it would drop ("N live changes are not saved as default and will be lost") and
  goes on with *Install anyway*; the mode *Automatic* installs all the same and its log line
  says how many it dropped.
- **Import:** an import (Settings, `POST /api/v1/import`, a backup's mappings only) is live
  too: save it as default to keep it after a restart. The port pools it brings are saved, and
  so are the bootloader settings of its mappings (3.9.0: an admin's import).
- **REST API and cluster:** `GET /api/v1/live-changes`, `.../save-default`, `.../revert`
  ([REST API](rest-api.md)); the fleet view shows a peer's live changes with the same buttons
  (a peer running 3.4.0 or later: [LAN cluster](features.md#rest-api-and-lan-cluster)).
- **Audit log:** a live edit keeps its record (`mapping_save`, `api_mapping_patch`,
  `can_bus_update`, …) with `(live)` after its detail; saving and going back are
  `mapping_save_default`, `mapping_revert`, `can_bus_save_default`, `can_bus_revert`,
  `live_save_all`, `live_revert_all` (the REST API's with `api_` in front).

---

**Next:** [Traffic history of serial and network lines](line-history.md) · **Related:** [Change history](change-history.md) · [Usage](usage.md) · [REST API](rest-api.md)
