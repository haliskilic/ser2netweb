---
title: "REST API: /api/v1, tokens, OpenAPI"
description: "The JSON REST API at /api/v1 for automation: bearer tokens, mappings, live changes, traffic history, console sequences, bootloader jobs, OpenAPI."
---

**🌐 [Türkçe](../tr/kilavuz/rest-api.md) · [English](rest-api.md)**

# REST API

Alongside the browser UI, a JSON API at `/api/v1` for automation. Authenticate with
`Authorization: Bearer <token>`; generate the token under **Settings → REST API token**
(shown only once). Full description: `GET /api/v1/openapi.json`.
**Your own tokens:** under **Settings → Access tokens** every signed-in account makes tokens
for itself (a script, the `ser2netweb-can` client): such a token acts as you, with your role
as it is now and at most the role you give it, and the audit log names you and the token
(`alice (token:laptop)`). Revoke it there; deleting the account deletes its tokens, and a
version without them (3.1 and older) drops them. An admin sees and revokes everybody's, and
can switch them off for every account (the switch at the end of *Access tokens*;
`"personal_tokens_enabled": false` in `config.json`): no account can make one then, and the
tokens there are refused with 401 (`personal access tokens are switched off`), an open CAN
stream's too, until they are switched on again; they are kept, not deleted, and a CAN
adapter lent over USB/IP with one of them goes back. On is the
default, and the tokens under *REST API token* are not affected. A version without the
switch (3.3 and older) doesn't know it: there the accounts' tokens work again, and its first
save of `config.json` drops the key, so after upgrading again the switch is on until an
admin switches it off once more. That goes for an update that puts the version before back
by itself (*rolled back*, see [Updates](updates.md)) too: after one, look at the switch.

```bash
TOKEN="s2n_..."   # generated in Settings
# all mappings (config + live status)
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings
# create a mapping
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"PLC-1","kind":"net","serial":{"port":"/dev/ttyUSB0","baudrate":9600},
       "network":{"mode":"server","bind_ip":"0.0.0.0","port":4001}}' \
  http://HOST:8080/api/v1/mappings
# change some fields only (JSON merge patch): here the TCP port
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/merge-patch+json" \
  -d '{"network":{"port":4002}}' http://HOST:8080/api/v1/mappings/<id>
# start / stop / restart
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/stop
# record the traffic for 15 minutes, then list and fetch the trace files
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"minutes":15}' http://HOST:8080/api/v1/mappings/<id>/capture
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/traces
curl -H "Authorization: Bearer $TOKEN" -O http://HOST:8080/api/v1/mappings/<id>/traces/<id>-capture.log
```
Endpoints: `GET/POST /mappings`, `GET/PUT/PATCH/DELETE /mappings/{id}`,
`POST /mappings/{id}/{start|stop|restart}`, `GET /mappings/{id}/default`,
`POST /mappings/{id}/{save-default|revert}`, `GET /live-changes`,
`POST /live-changes/{save-default|revert}`, `GET/DELETE /mappings/{id}/traces`,
`GET/DELETE /mappings/{id}/traces/{name}`, `POST/DELETE /mappings/{id}/capture`,
`POST /import`, `GET /status`, `GET /ports`,
`GET/PUT /pools` (the port pools with their state; `PUT` replaces them all:
`{"pools": [{"name": "lab", "port": 3000}]}`, also `bind_ip`, `enabled`, `rotate`),
`GET /metrics`, `GET /info` (ser2netweb's version, the API's version and its `features`),
`GET /health` and `GET /openapi.json` (both unauthenticated).
**Change history** (`change-history` in `features`, [Change history](change-history.md)):
`GET /config/versions` (`?mapping=<id>` / `?can_bus=<id>`: the versions that changed it)
answers `{"versions": [{"id", "kind", "time", "written_by", "current", "readable",
"previous", "changes": {"mappings": [{"id", "name", "change"}], "can_buses": [...],
"settings": [...], "settings_hidden"}, "author": {"user", "via", "time"}, "who": [{"time",
"user", "action"}], "who_more"}]}` (`id`: `live`, `default` or a backup's file name;
`author` and `who` for operator and admin tokens: `via` is `web`, `rest`, `cluster`, `cli`,
`signal`, `system` or `file`, with `ip` and `what` (the request) for an admin token;
`author` is `null` for a version written before 3.6.0, whose `who` are the audit records
near its time, with `detail` and `ip` for an admin token). `GET /config/diff?from=<id>&to=<id>` (`to`: `live` when
left out; also `?mapping=` / `?can_bus=`) answers `{"from", "to", "same", "mappings":
[{"id", "name", "change", "fields": [{"path", "from", "to", "secret"}]}], "can_buses": [...],
"settings": [{"section", "change", "fields"}], "settings_hidden"}` (a value left out: that
version has no such setting; a secret only as `"********"`; the settings sections other
than `pools` for an admin token only). `POST /config/restore` with `{"version": "<backup>",
"mapping": "<id>"}` (or `"can_bus"`, an admin token) answers `{"kind", "id", "name",
"version", "as_new", "changed", "secrets_missing", "databases_left", "saved": false,
"live_change"}`: a live change, checked as an edit (`400`), `404` for an unknown version
or an id it doesn't have, `409` for a backup that can't be read. The secrets stay the
current item's where the version uses the same endpoint; `secrets_missing` lists those the
version has set that are empty now and must be filled in (a `PATCH`): `{"field", "reason":
"none" | "endpoint", "differs": [...]}`; `transmit_off` what of a CAN bus's sending comes
back off (`bus.listen_only`, `bus.loopback`, `tx.periodic[<id>] (0x<identifier>)`,
`signals.autostart`, `tx.enabled`). In `GET /config/versions`, `"pending": true` marks a
version whose `changes` are not worked out yet (a later call has them), and `kept` a version
an admin keeps (`config-keep` in `features`): `null`, or `{"note"}` with `by` and `time` for
operator and admin tokens. `PUT /config/versions/<backup>/keep` with `{"note": "..."}` (the
body is optional; an admin token, `403` for the others) keeps one, a kept one gets the new
note; `DELETE` the same stops keeping it. Both answer `{"version", "kept", "changed",
"kept_count", "kept_max"}` (`changed`: `false` when it was kept with that note already, or
was not kept); `400` for a note that is not one line of text of at most 200 characters,
`404` for an id that is no backup (`live`, `default` included), `409` `kept_limit` when 10
are kept already, `409` `kept_unreadable` while `backups/kept.json` can't be read (then
`GET /config/versions` answers `"kept_unreadable": true` and shows no `kept`; nothing is
pruned, so the backups grow until the file is fixed or removed).
A mapping's bootloader (API 1.12.0, feature `change-history-bootloader`): for operator and
admin tokens a mapping's board settings and default environment are its fields in
`/config/diff` (paths `bootloader.type`, `bootloader.options.…`, `bootloader.custom.…`,
`bootloader.credentials`, `bootloader.default.…`), and a mapping whose only change is its
bootloader is in `/config/versions` with `"only_bootloader": true` (also for `?mapping=`); a
viewer token gets nothing of it. The settings section `bootenv` holds the profiles and the
reset queue. `POST /config/restore` of a mapping adds `"bootloader"`: `restored` (an admin
token: its board settings and default environment are back as the version has them,
written to `config.json` at once; `changed` stays the mapping's own settings), `same`,
`left` (with `"bootloader_left_reason"`: `admin_only` — an operator token's restore leaves
it when an admin's would change it —, or `invalid`: what the version has can't be used now)
or `none` (no bootloader in the version nor now); and when they apply `"bootloader_problem"`
(the version's board settings were left: why), `"bootloader_default_problem"` (its default
environment was left: why — the board settings and the default environment come back each
on its own), `"bootloader_secrets_missing"` (`["credentials.webhook_url", …]`: set in the
version, empty now; never taken from it), `"bootloader_reset_none": true` (its webhook reset
came back as none: no URLs now) and `"bootloader_profile_missing"` (the restored default
environment's profile, gone: kept as it is).
```bash
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/config/versions
curl -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/config/diff?from=config-20261212T101500Z.json&mapping=<id>"
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"version": "config-20261212T101500Z.json", "mapping": "<id>"}' \
  http://HOST:8080/api/v1/config/restore
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"note": "before the firmware update"}' \
  http://HOST:8080/api/v1/config/versions/config-20261212T101500Z.json/keep
```
**CAN buses** (`can` in `features`): `GET /can/adapters`, `GET/POST /can/buses` (creating,
changing and deleting a bus takes an admin token), `GET/PUT/PATCH/DELETE /can/buses/{id}`,
`POST /can/buses/{id}/{start|stop|restart}`, `GET /can/buses/{id}/default`,
`POST /can/buses/{id}/{save-default|revert}`, `GET /can/buses/{id}/status`, `.../ids`,
`.../frames?after=SEQ&limit=N` (the ring buffer; ask again with its `next`: a bus that started
anew numbers its frames from 1 again, and a `SEQ` past its last frame then gives the ring from
its start, with a `last_seq` below that `SEQ`; another `since` than before says that it started
anew), `POST .../send` (one frame or a list,
`{"id": "123", "data": "0102"}`; each frame's result once its echo came, within a second, or
`?wait=` 0 to 30 seconds; the answer's `batch` names the send and `done` says whether every
frame has its result; API 1.13.0, feature `can-send-batch`), `GET .../send/{batch}` (what became of each frame: `state` `running` or
`done`, `summary`, `results` in the order sent, `?results=false` for the summary only,
`?wait=` up to 30 seconds for the send to end first), `DELETE .../send/{batch}` (drops its
frames still queued: `failed`, error `cancelled`; those already in the adapter can't be taken
back), `GET/POST .../periodic`, `DELETE .../periodic/{job}`, `PUT .../settings` (bit timing and
modes now: a live change of the bus), `POST .../flush`, `POST .../busrestart`, `POST/DELETE .../lock`. The
live traffic is a WebSocket at `/api/v1/can/buses/{id}/stream` (subprotocol
`ser2netweb.can.v1`) with the same token, or the web UI's sign-in. Lending a bus's USB
adapter (exclusive mode): `GET/POST/DELETE /can/buses/{id}/lend` (`can-lend` in `features`);
the CAN guide: [`docs/CAN.md`](../CAN.md).
A send's batch is for the token or account that sent it and for admins (others get 404); it is
kept 10 minutes after it ends, at most 64 per bus (the oldest that ended goes first) and 16
running ones of one sender per bus, in memory only (beyond that a new send works as before and
its `batch` is `null`). A send ends once every frame has its result, when its bus stops,
restarts or is deleted, or 2 s after its longest `max_age_ms`: a frame without a final result
then — still queued, or already in the adapter (which may have gone out all the same) — is
`failed` with the error `session-closed`. The wait runs on the server's event loop and holds no thread. A
frame's `max_age_ms` above 600000 (10 minutes) counts as 600000. Each `POST …/send` is a sender
of its own for the bus's burst for a lone sender ([CAN](../CAN.md)): to keep the burst and
the order, send the next part once the previous is done (`GET …/send/{batch}?wait=`), or raise
`tx.session_queue` and send one larger list.
A bus's tools (its page has a tab for each): `GET .../diagnosis` (what is most likely wrong,
worst first, with what to try) and `GET /can/health` (this computer's CAN side: kernel,
modules, USB adapters, the helper; also logged at start-up); the bit-timing calculator, which
needs no bus, `GET /can/bittiming?controller=mcp2515&clock=8000000&bitrate=125000` (every
valid setting, the registers, what Linux picks; Kvaser, STM32 bxCAN/FDCAN, FlexCAN, MCP2515,
SJA1000, ESP32 TWAI) and `GET /can/bittiming/registers?controller=bxcan&BTR=0x001E0003`;
jobs, run as the token's user through the bus's transmit policy: `POST .../jobs
{"kind": "canfdtest", "params": {...}}` (`canfdtest`, `sequence`, `id-sweep`, `generator`,
`timing-matrix`, `latency`, `expect`, `responder`, `bitrate-scan`; `GET .../jobs` lists their
parameters), `GET .../jobs/{job}`, `DELETE` cancels it, `.../result?format=json|csv`;
databases: `PUT .../databases/{name}` (a DBC, ARXML, KCD or SYM file as the body, up to 16 MB,
admin token; a running bus answers once it has read the file but waits 10 s at most: a file not
read by then is listed `"loaded": false` for now; right after an upload, an attach or the bus's
start, the calls that need the databases wait up to 10 s until they are read: the database
list, `GET .../signals`, `.../signals/messages`, `.../signals/decode`, `.../signals/send`, `GET
.../restbus` and its `start`, `values` and `send`, a capture or timeline with a signal trigger;
the simulation's `stop` and `reset` and `.../signals/history` never wait), `DELETE
.../databases/{name}` (detaches the file and deletes it once a reading under way has ended:
at most 10 s, and 2 s more while another program holds the file open; it stays,
`"kept": true`, while the bus's default attaches it or the bus attaches it again meanwhile;
a file that can't be deleted answers `500` `save_failed`, detached all the same), `GET
.../signals` (the decoded values), `.../signals/history`,
`.../signals/decode?id=123&data=0102`, `POST .../signals/send {"message": "Engine", "values":
{"Speed": 50}}` (counters and checksums of `signals.e2e` filled in); the rest-bus simulation:
`GET .../restbus`, `POST .../restbus/start {"nodes": ["GW"]}`, `.../stop`, `PUT
.../restbus/values {"message", "signal", "value"}`; recordings (`can-record` in
`features`): `GET .../recordings`, `GET/DELETE .../recordings/{name}`, `GET .../ring?format=
pcapng&last_s=60` (the recent frames as a file), `POST .../captures {"start": {"kind":
"frame", "can_id": "1A5"}, "pre_s": 5, "post_s": 10}`, `POST .../replays` (`{"file": ...}`
or the log file as the body), `/can/timelines` (operator tokens); a live pcapng stream:
`GET .../pcap`; `POST .../identify` blinks the adapter's LED. A bus's `alerts` and `mqtt` sections are
settings (`PATCH /can/buses/{id}`); the MQTT passwords are never in an answer (`********`),
and a blank or masked one sent back keeps the stored one (`null` removes it);
a token or password among an adapter's python-can `args` is masked too, and kept when it is sent
back masked. The web UI's own endpoints
(`/api/status`, the dashboard's table, which answers `204` or only the changed counters to a
page that sends back its `X-Content-Hash`) are for the browser: scripts use `/api/v1`.

**Live and default settings** (`live-settings` in `features`, API 1.7.0): a change through
the API is live, as one in the web UI ([Live and default settings](live-settings.md)):
its answer has `"saved": false`, every mapping and CAN bus in an answer has `live_change`
(`null`, `"changed"`, `"added"`), and a restart of ser2netweb runs the default again. **A
script that changes mappings or CAN buses has to save its change as default to keep it
across a restart:**
```bash
# what differs from the defaults
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/live-changes
# keep one mapping's change, or put it back to its default
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/save-default
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/revert
# several at once (no body: every live change; CAN buses need an admin token)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"mappings": ["<id>", "<id2>"]}' http://HOST:8080/api/v1/live-changes/save-default
```
`GET /mappings/{id}/default` answers the default (`404` for a mapping that exists live
only; secrets masked for a viewer token, as `GET` masks them). `POST .../save-default` and
`.../revert` work for a mapping deleted live too and answer `{"id", "name", "change",
"saved", "live_change"}` (`change`: the live change it had, `null`: there was nothing to
do; `warnings`: what was put back but did not start); `GET /can/buses/{id}/default`,
`POST .../save-default` and `.../revert` the same for a CAN bus (admin token, as its edits).
`POST /live-changes/save-default` and `/live-changes/revert` take `{"mappings": [...],
"can_buses": [...]}` (a kind left out: none of it, `null`: all of it, no body: everything;
another key: `400`), all or nothing; an operator token gets `403` when CAN buses are part
of it, and its call never takes a CAN bus. Errors: `404` for
an id neither live nor saved, `409` (`conflict`) when the result would clash with the
version of another mapping or bus that the call leaves out (the detail names it: take it
too, or all), `500` when `config.json` can't be written. `PATCH /mappings/{id}` takes
`If-Match` too (`412` when stale). GET /live-changes: `{"count", "mappings": [{"id", "name",
"change"}], "can_buses": [...]}`, also what was deleted live (`"removed"`).

**`PUT` replaces the whole mapping.** Every field the body leaves out gets its default, as in
a new mapping: listen on `0.0.0.0` port 4001, no client allow-list, not read-only, enabled
(a stopped mapping starts), TLS, MQTT and the trace off, no USB identity (`serial.match`),
and `kind` `net` (a serial↔serial bridge becomes a network listener). So either `GET` the
mapping, change it and `PUT` all of it back, or use **`PATCH`**: an RFC 7396 JSON merge patch
that changes only what the body names. An object merges into the stored one
(`{"network":{"port":4002}}` keeps the bind address and the allow-list), a list or a value
replaces it, and `null` resets a field to its default (`{"network":{"allowed_client_ips":null}}`).
In a `POST` or `PUT`, `null` leaves a setting unset; a number, a protective switch
(`mqtt.tls_check_hostname`), `serial.exclusive` and `network.tcp_keepalive` then have their
default.
The result is checked like any edit; a refused patch changes nothing (HTTP 400). A change
is live until it is saved as default (above); a save as default keeps the previous
configuration in `backups/`.
**Trace files:** `GET /mappings/{id}/traces` lists a mapping's trace files (`name`, `size`
in bytes, `time` last written as Unix time; also `tracing`, the `file` written now and
`capture_until`). Listing them and downloading one (`GET .../traces/{name}`, recorded in
the audit log) need an **operator or admin token** — traces hold what is sent to the device
too, and a viewer gets no Trace files tab in the web UI either (`403` for a viewer token). `DELETE .../traces/{name}` deletes one file, `DELETE .../traces` all of them (a trace
that is on goes on in a new file). `POST /mappings/{id}/capture` with `{"minutes": n}`
(1 to 1440) starts a timed recording as the Trace files tab does, again while one runs sets a
new end, `DELETE .../capture` ends it; a mapping that is traced by its `trace_both` answers
`409`. `options.trace_until` (when the capture ends) is read-only: a `PUT`, `PATCH` or
`POST /mappings` ignores what its body has there (a `PUT` without it keeps the capture),
and so do imports; a copy of a mapping has no capture.
`GET /mappings/{id}` answers the mapping's revision in `ETag`: send it back in `If-Match`
with a `PUT`, `PATCH` or `DELETE` to change the mapping only if nobody changed it since (else `412`,
`precondition_failed`); without `If-Match` they work as before.
Start and stop are idempotent: starting a mapping that already runs with its settings, or
stopping a stopped one, changes nothing (`"changed": false`; its clients, serial port and
MQTT connection stay) — use `restart` to restart a running mapping, e.g. to send its open
string again (a renewed TLS certificate at the same paths is also read by a reload of
`config.json`, without dropping clients). A `PUT` or `PATCH` with the mapping's own
settings changes nothing either.
A value may be sent as text (`"9600"`, `"false"` is false); one that is not of the setting's
type is refused with `400` and the setting's path (`serial.baudrate: "fast" is not a whole
number.`). A protective switch (`read_only`, `tls`) takes only JSON `true` / `false`: text is
refused (`network.read_only: use true or false (JSON booleans), not a string.`), and so is an
import of such a file. In a hand-edited `config.json`, text in a protective switch
(`read_only`, `tls`, `require_login`, `tls_verify`, `start_tls`, `mask_personal_data`, the
MQTT `tls_check_hostname`) keeps it on unless empty, as before 2.9.0, with a start-up note. The switches that turn something on only when set to
JSON `true` (`dual_stack`, `udp_broadcast`, `disconnect_without_device`, `open_on_connect`, `poll_with_clients`,
the MQTT `tx_enabled`, `proxy_hsts`, `email_separately`) refuse text as
well; in a hand-edited `config.json` it leaves them off, with a start-up note. Keys that are
not settings are ignored and named in the response's `warnings` list. Every call refuses with
`400`, before it changes anything, a JSON body nested more than 64 levels deep (`invalid_json`)
and one with an unpaired surrogate escape anywhere in it, in a key too (`validation`: a text cut
in the middle of an emoji, `"\ud83d"` without its second half, which can't be stored;
`POST /import` names a key with one in `warnings` and ignores it). An unexpected server error
is a JSON `500` too, an unknown path a `404` (`not_found`), a method the path doesn't have a
`405` (`method_not_allowed`, the ones it has in `Allow`).
A mapping's content rules are `options.content_rules` (a list of `{"name", "match",
"pattern", "direction", "min_interval_s", "enabled", "disabled_reason"}`; the API feature
`content-alerts`; left
out of an answer when there are none): one that can't be used is refused with `400` and
the reason (`Content rule 1: one search of a test text took longer than 1 s on this machine ...`), one
whose regular expression may take long is taken with a `warnings` entry; see
[Content alerts](content-alerts.md).
A change that can't be saved changes nothing: `400` (`validation`) when the configuration
would not validate — a start that would share a serial port, an MQTT client ID, a
Sparkplug B edge node or a command topic with another enabled mapping, for example — and `500` (`save_failed`) when `config.json` can't be written (a full or
read-only disk; now that a change is live, only a save as default writes it, and an import
that brings port pools or bootloaders). A stop always stops.

**Many mappings in one change:** `POST /import` takes what **Settings → Mappings export / import**
writes or `GET /mappings` answers (`{"mappings": [...]}`), a whole `config.json` (only its
mappings are used) or a classic `ser2net.yaml` / `ser2net.conf`. `?mode=merge` (the default)
updates a mapping with the same id, else the same name, and adds the others (a mapping it
updates keeps the settings the body doesn't have, and the stored password where the body has
the mask `********`; a mapping it adds then has none);
`?mode=replace` makes the body's mappings the only ones. It is one save — one backup, all
or nothing: a result that isn't valid (two mappings on one port, ...) is refused whole
(HTTP 400) and nothing changes. The CAN buses of an export or a `config.json` (`can_buses`)
are imported the same way with an admin token only (another token's import leaves them out,
with a warning); a body without them leaves the CAN buses as they are. So are the mappings'
bootloaders of the body (3.9.0, feature `import-bootloader`: the `bootenv` of an export or a
`config.json`, taken as the import form takes them — see *Bootloaders travel with their
mappings* in [Configuration & state files](configuration.md)): another token's
import leaves them (a warning; `bootloaders_left_out`), and each mapping's row has its
`bootloader` after the import (`type`, `profile`, `from`: `file`, `kept`, `left` or `none`,
`left_out`: the parts of the body that can't be used, `changed`, `secrets_missing`: the
secret fields to fill in) and `notes`. `?dry_run=true`
answers what it would do (each mapping added, updated, unchanged or removed, and why it
would be refused) without changing anything:
```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  --data-binary @ser2netweb-mappings.json "http://HOST:8080/api/v1/import?mode=merge&dry_run=true"
```
**Prometheus with the token:** `GET /api/v1/metrics` answers the same metrics as `/metrics`
(which needs a web UI session) to any API token:
```yaml
scrape_configs:
  - job_name: ser2netweb
    metrics_path: /api/v1/metrics
    authorization:
      credentials_file: /etc/prometheus/ser2netweb-token   # the token, e.g. a viewer one
    static_configs:
      - targets: ["HOST:8080"]
```
The token has the role chosen when it was generated (*Change the role only* changes it and
keeps the token): a `viewer` token may only read (GET)
and gets stored secrets (the MQTT password and client key password, a mapping's TLS key
password) masked as
`********`; a `PUT` or `PATCH` that sends that mask back keeps the stored password. An `api_token_role` in `config.json` that is not a
role counts as `viewer`, and the start-up log says so.

**One token per client:** under **Settings → REST API token → More tokens** an admin adds
named tokens next to that one, each with its own role (`viewer` reads only, `operator` may
also change) and, if wanted, an expiry in days — say a read-only token for Prometheus or a
dashboard and a write token for the deployment script, so not every client holds a token
that can change mappings. The audit log names the token that acted (`api-token:NAME`; the
first token stays `api-token`), revoking one leaves the others working, an expired one gets
HTTP 401 `{"error":"unauthorized","detail":"API token expired"}`, and Settings shows when each
was last used (since ser2netweb started; never written to disk). The first token works as before
(`api_token_hash` / `api_token_role` in `config.json`); named tokens are kept in
`api_tokens`, which 2.8 and older drop (their first token keeps working). Two more roles
(3.5.0) are **scopes** for another node's *Fleet updates* page: **Fleet: monitor** reaches
`GET /api/v1/info`, `/status`, `/health` and `/updates` only, **Fleet: monitor and update**
also `POST /api/v1/updates`, `/updates/install` and `/updates/approve` ([*Fleet updates*](fleet-updates.md#fleet-updates)
on the *Automatic and fleet updates* page); every other route refuses them. They are kept in `scoped_api_tokens`,
which a release before 3.5.0 drops: there they stop working. Two more scopes (3.6.0):
**History: read** reaches the traffic history's reading calls only (below),
`GET /api/v1/info` and, since 3.13.0, the reading tools of the
[MCP endpoint](ai-assistants.md) (for an AI assistant or a test rig that is to work on some lines
only, make a [assistant token](#assistant-tokens)); **Bootloader: apply** (`bootenv-apply`) reaches
only the [bootloader environment](bootloader.md)'s calls (`/api/v1/bootenv/...`,
`/api/v1/mappings/<id>/bootenv...`) and applies there as an admin does, in every mode. A
release before 3.6.0 ignores a token with only these (it stops working there; see below).

**Several scopes on one token** (3.6.0): the role **Scopes (tick them below)** makes one token
with the scopes ticked — say *Fleet: monitor* and *History: read* for another node that
shows this node's updates and its history — which reaches what any of them reaches, nothing
else. A token's scopes are changed in place by an admin in the web UI (**Scopes…** on its
row; for scripts of an admin's session, `PATCH /api/scoped-tokens/{id}` `{"scopes": [...]}`
with its `X-CSRF-Token`): whatever uses it keeps working without a new token, and the audit
log has `api_token_scopes`. Scopes are credentials, so **no API token changes them**, an
admin's neither (`PATCH /api/v1/scoped-tokens/{id}` answers `403`); an admin's token lists
them (`GET /api/v1/scoped-tokens`, never a token or its hash). `GET /api/v1/info` names them
in `caller.scopes`. In `config.json` such a token has `"scopes"` (all of them) and `"scope"`,
the one a release before 3.6.0 reads: the narrowest fleet scope it has (*Fleet: monitor*
before *Fleet: monitor and update*), else one 3.5 does not know. So after a downgrade a token
with a fleet scope keeps exactly that one there (fleet monitoring goes on), one without is
ignored there — never with more than it had. Where an edit by hand makes `"scope"` say less
than `"scopes"`, the token keeps what both give it (a note at the start). A scope this release
does not know (one of a later release) is left out with a note; a token left with none is
ignored, and reaches nothing.

**Traffic history** ([Traffic history](traffic-history.md); API 1.10.0, feature
`traffic-history`):
`GET /history` lists every line (`key`: `m-<mapping id>` or `c-<bus id>`, `label`, `kind`,
`used`, `limit`, `oldest` / `newest` in ns, `coverage_s`, `recording`, `paused`, `chain`,
`deleted`); `GET /history/{key}` one of them. `GET /history/{key}/sessions?from&to&cursor&limit`
pages the sessions newest first (`next`: the cursor of the next page).
`GET /history/{key}/events` pages the events (`from`, `to`: RFC 3339 or epoch ns; `session`,
`dir` (`to`, `from`, `A>B`, `B>A`), `type` (comma-separated record types), `q` (text), `qhex`
(bytes), `can_id` / `can_mask` (hex); `cursor`, `limit` 1–5000 (500), `order` `asc` / `desc`;
`text=1` adds a mapping's bytes as text, `modbus=1` the Modbus frames, on by default for a
Modbus gateway); the answer has `events` (`no`, the cursor; `ts` in ns; `type`; `sid`; a data
record's `dir`, `len` and, for a token that sees the traffic, `hex`, `can_id`, `text`,
`modbus`; a JSON record's `attrs`; a viewer token gets no `meta`), `next`, `complete`
(`false`: cut short by the limit, at about 8 MB of answer, by the 3-second budget or by a
newer page of the same token on the line: go on with `next`), `full` (the page ended at its
limit or size), `cancelled` (a newer page ended it), `last` (where a tail goes on with
`order=asc`) and the page's `sessions`. The newest page shows what was written, a second old
at most. `GET /history/{key}/export?format=` text, csv, jsonl,
pcapng, candump, asc, trc, blf, raw, sessions-csv or sessions-json, with the same filters (a
session list: `from`, `to` and `session`; the others are ignored),
`gzip=1`, `utc=1`, `content=hex|text|both` (text) and `modbus=1`, streams the file (audited
as `api_history_export`; `HEAD` answers the headers only and is not audited; `400` for a BLF
of more than 500 000 records, `501` for BLF without python-can, `507` without room for it).
`from` and `to` are times of the years 1 to 9999 (else `400`), or (3.13.0, feature
`history-marks`) `mark:<id>`, the newest mark with that id, or `no:<record number>`; `404`
`no_mark` when there is none. `POST /history/{key}/marks` `{"text": "run 812 begins", "id":
"run-812-start"}` (`id` may be left out; an operator or admin token) sets a [mark](traffic-history.md#marks)
now and answers `201` with its `no`, `time` (ns), `text`, `id` and `user` once it is written; `409` `off`
when the line's history doesn't record, `429` past 60 a minute on the line, `503` when it could not be
written. `GET /history/{key}/marks?from&to&cursor&limit` lists them, newest first. Every reading call answers
`429` while the token runs 2 of them (2 downloads) or everybody 8 (4, one of them kept for
operator and admin tokens; a viewer token's session lists: 1, and 2 for all viewers): try
again after `Retry-After`. A download whose client takes less than 1 KB/s for a minute is
broken off. `GET /history/{key}/verify`
checks the hash chain (`status`: verified, broken, empty; `broken_at`, `problem`).
`GET /history/settings` answers the sizes and the disk. A viewer token gets the events without
the traffic, and `403` for a search in it or a download that holds it; operator and admin
tokens and History: read get it all. **No token changes a size or deletes** (`PUT
/history/settings`, `PUT /history/{key}/settings`, `DELETE /history/{key}` answer `403` to
every token, an admin's too): an admin does that in the web UI.

**Archive destinations** ([Archive destinations](archives.md); API 1.10.0, feature
`history-archive`). A destination sends the history off the host and holds credentials, so
**no token changes, tests or runs one** (an admin's own access token neither): every call
below but the three `GET`s answers `403` to every token; an admin does those in the web UI,
whose page makes the same calls under `/api/history/archive/...` (an admin's session, the
`X-CSRF-Token` header), audited. The `GET`s take an admin token (the REST API token with the
admin role, an admin's own access token; `403` for operator, viewer and scoped tokens):
`GET /history/archive` lists the destinations with their `status` (`state`: idle, uploading,
ok, waiting (a raw archive that has everything but the segments still being written: nothing
is wrong), partial (some lines failed: `line_errors` has each with why), failing, host-key,
unavailable, off; `last_ok`, `error`, `failures`, `next_try`,
`next_due`, `files`, `bytes`, `missed` and `missed_acknowledged` (the records dropped before
they were sent, and of them what an admin acknowledged), `last_file`, `unsent` per line,
`waiting` (the lines whose rest is in the segment being written), `behind`, `lines`:
each line's watermark `no` and file number `seq`, `backup_at`: when the last configuration
backup went (Unix time; `null`: none)), what kinds there are (and which miss their
package), the formats, schedules and template fields; `GET /history/archive/{id}` one
destination; `GET /history/archive/preview?template=&line=&format=&gzip=` the name a file
would get now. A destination's answer has its secrets as `********` where set. The web UI's
calls: `POST /history/archive` adds one (`name`, `protocol`: folder, sftp, ftps, ftp, smb, webdav, s3; `host`, `port`, `url`,
`username`, `folder`, `bucket`, `region`, `s3_addressing`, `ca_file`, `plain_trusted`,
`credentials`: `password`, `ssh_key`, `ssh_key_passphrase`, `secret_key`; `format`,
`can_format`, `gzip`, `lines` (`[]`: every line), `schedule`: hourly, daily, segment;
`template`, `backups`, `enabled`); `PUT` (the fields given change; a secret left out, `""` or
`********` stays, `null` removes it) and `DELETE /history/archive/{id}`; `POST
/history/archive/{id}/test` (or `POST /history/archive/test` with a destination not saved
yet; `id` there takes a saved one's secrets) connects, signs in and checks the folder, writing
no file: `ok`, `detail`, and for an SFTP server whose key is not the confirmed one
`host_key`, `fingerprint`, `changed`; `PUT /history/archive/{id}/host-key` `{"host_key":
"ssh-ed25519 AAAA…"}` confirms it; `POST /history/archive/{id}/upload` starts a round now
(`202`); `POST /history/archive/{id}/acknowledge` (body `{}`, or `{"missed": N}`: the count
shown, acknowledged up to it) clears the warning of the records dropped before they were
sent (`acknowledged`: how many, and the `status`); `PUT /history/archive/passphrase`
`{"passphrase": "…"}` sets the backup passphrase
(`null` removes it), which is never answered. A failing line's own back-off is in its status
as `line_next_try`, records of a block that can't be read as `damaged`.

**Other nodes' history** (feature `history-fleet`; [Other nodes and All
history](traffic-history.md#other-nodes-and-all-history)): `GET /history/overview` lists every node
(`node`: this node's and a cluster node's node ID, `fleet:<id>` for a remote node of *Fleet
updates*, `""` for a cluster node added by hand that has not answered yet; `name`,
`kind` `self` / `peer` / `remote`, `status` `ok` / `old` / `unreachable` /
`forbidden` / `busy` / `error`, `detail`; `addr`, `url`, `version` and `detail` of the other nodes for
an admin's token only, empty for any other) with its `lines` (as `GET /history`, plus
`archived`: the last upload to an archive destination, epoch seconds, or `null`);
`?nodes=local` this node only. `GET /history/search?address&user&kind&from&to&line&limit&nodes`
searches the sessions of every node's lines (metadata only, newest first; `nodes`: `all`,
`local` or node IDs; `truncated`: more matched than `limit` (at most 1000); `complete: false`
(at the top and in that node's `nodes` entry): a node's search stopped at its 3-second budget,
or it did not run there - `status` `busy` (no place for it now), `error` (no answer) or
`unreachable` (the node is down, or `nodes` has an ID that no node has now); one search
per user at a time). `GET /history/nodes/{node}`, `/history/nodes/{node}/{key}` and
its `/sessions`, `/events`, `/export`, `/verify` are the calls above for another node's line,
through this node: the token's role applies here too (a viewer token gets no traffic), and that
node's rules there. A node before 3.6.0 answers `501` `old_node` ("history needs 3.6 on
<node>"), one that does not answer `502`; a remote node whose token has no History: read there
`403`; an answer of another node larger than this node takes `413` (ask for fewer records);
one without room on its data disk for a download `507`. More than 8 downloads and chain checks
(`/verify`) through this node at a time, or more than 3 of one user or token, answer `429`; so
do reads of cluster nodes' lines (`/sessions`, `/events`) that find no place within a few
seconds: 2 at a time per user or token, 6 for all requests to cluster nodes for their history.
A chain check takes as long as it takes there, minutes for a line of several GB; a node of an
older release may not answer in time (`502` `timeout`): its check goes on there, and the
line's `chain` has the result.
A `HEAD` of `/export` is a `HEAD` there: the headers, nothing made, not audited.
The `detail` of another node's error is that node's own text for an admin's token, a plain
one ("<node> does not answer") for any other.

**The serial line of a mapping** (3.13.0; a viewer token may only read): `GET
/api/v1/mappings/<id>/lines` (feature `lines`) answers `dtr` and `rts` (`true`: asserted; `null`:
the port is closed or has no such line), `open` and the names of the mapping's `actions`
(`options.line_actions`: `name`, `steps`, `confirm`; [the steps](console.md#dtr-rts-and-reset-patterns)).
`POST` takes `{"dtr": true, "rts": false}` (one or both), `{"pulse": "dtr", "ms": 100}` (the
line's other state for that long, then back), `{"action": "ESP32 reset"}` or `{"steps": "dtr off, rts on,
100 ms, rts off"}`, and with any of them `"capture_s"` (0 to 30): the answer then comes that
much later, with `captured`: what the device sent from the first change on, as `text`, `hex` and
`base64` (at most 64 KB; `dropped`: bytes past that). Refusals: 409 `unsupported` (`reason` as
below), `busy` (`job`), `port` (not open), `no_lines`, `in_use` (flow control or RS-485 drives
the line), `rfc2217` (a connected RFC 2217 client sets the lines); 404 `no_action`; 429 `limit`
(32 calls wait for devices already).
```bash
# reset a board and read what it prints in the next 5 seconds
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"action":"ESP32 reset","capture_s":5}' http://HOST:8080/api/v1/mappings/<id>/lines
```

`POST /api/v1/mappings/<id>/break` (feature `break`) sends a serial BREAK: without a body one of the
mapping's length (`options.break_ms`), `{"ms": 500}` one that long (50 to 3000); the answer is
`{"sent": true, "ms": 500}`. `{"sysrq": "s"}` sends a BREAK and that Linux SysRq key (a lower-case
letter or a digit; nothing asks before `b` or `c`), and answers with its `job` once both went out
(202 when that takes longer than 10 seconds).
`{"repeat_for_s": 30}` (1 to 60) sends one every second for that long and answers 202 with the
`job`, which `POST /console/jobs/<job id>/stop` ends. Refusals: 409 `unsupported`, `busy`, `port`
(not open, it can't send one, or it closed meanwhile), `stopped` (the SysRq job was stopped), 429 `limit` ([BREAK and SysRq](console.md#break-and-sysrq)).

**One question, one answer** (3.13.0, feature `exchange`; an operator or admin token): `POST
/api/v1/mappings/<id>/exchange` sends bytes to the device and answers with what came back. What to
send is `text` (in the mapping's console encoding, followed by `eol`: `cr` unless `lf`, `crlf` or
`none` is given), `hex` or `base64` (at most 64 KB; `eol` only when given). `until` says what ends the
answer, whichever comes first: `gap_ms` (the device was quiet that long after its last byte; 1 to
10000; `{"gap_ms": 100}` when `until` is left out), `delimiter` (these bytes, with `\r \n \t
\xHH`; part of the answer), `length` (bytes) or `regex`. `timeout_s` (5; at most 60) and `max_bytes`
(65536 at most) bound it in every case.
```bash
P=http://HOST:8080/api/v1/mappings; H="Authorization: Bearer $TOKEN"
# read a scale: the answer ends with CR LF
curl -H "$H" -d '{"text":"W","until":{"delimiter":"\r\n"}}' $P/<scale>/exchange
# {"reply":{"hex":"20 20 31 …","base64":"ICAxMi…","text":"  12.40 kg\r\n"},"bytes":12,"ended":"delimiter","ms":38,"more":0}
# switch a projector on (the commands differ by maker: see its manual)
curl -H "$H" -d '{"text":"PWR ON","until":{"regex":"OK|ERR"},"timeout_s":10}' $P/<projector>/exchange
# ask a UPS for its status line
curl -H "$H" -d '{"text":"Q1","until":{"delimiter":"\r"},"timeout_s":2}' $P/<ups>/exchange
```
The answer is `200` with `reply` (`text`, `hex`, `base64`), `bytes`, `ended` (`delimiter`, `length`,
`regex`, `gap`, `max` or `timeout`: it began and did not end in time), `ms`, and `more`: how many
bytes came right after the end, which are not in it. `504` `no_reply`: the device sent nothing. `409`
`unsupported` (`reason` as below; not for a Modbus gateway), `busy` (`job`: a sequence or a transfer
holds the port) or `port` (not open, it went away meanwhile, or the bytes were handed to the
port, which is not sending: flow control, say; they may still go out); `422` `regex`: the
regex was too slow on what came; `429` `limit`. `"sent": true` in an error says that the device got the
bytes. Worth knowing:

- The call holds the port alone while it waits: what other clients and consoles send meanwhile is
  discarded, as during a sequence. A script that asks often gets in the way of a console user.
- Calls on one mapping take turns, and wait for a reset pattern or BREAK under way, for
  `timeout_s` at most (then `409` `busy`).
- The answer begins when the bytes are handed to the port: a device that echoes puts the question
  into it, and one that speaks by itself its own text.
- A `gap_ms` below about 20 is not reliable with USB adapters and on Windows.
- No job is kept. The line's history has a session in the token's name, and the audit log an
  `api_exchange` record per token and mapping, every 10 minutes at most, with a count.

**Console commands, sequences and file transfers** (API 1.10.0, feature
`console-sequences`; [the user side](console.md)): an operator or admin
token (a viewer token gets 403, reading too). `GET /api/v1/console/library?mapping=<id>`
lists the shared items, that mapping's and — with a personal access token — your own;
`POST /console/library` adds one (the item's JSON plus `"level"`: `shared` needs an admin's
token, `mapping` with `"mapping"`, `personal` a personal access token), `PUT` / `DELETE
/console/library/<item id>` change or delete it. `POST /console/preview` answers the steps
with the values filled in. `POST /console/run` runs a library item (`"item"`) or one given
whole (`"sequence"`, `"command"`) on one mapping (`"mapping"`, `"params"`) or many
(`"targets": [{"mapping", "params"}]` or `"csv"`), and answers 202 with the job (or the bulk
run and its jobs); a repeating command takes `"repeat_for_s"` (default 3600, at most 86400)
and `"repeat_count"` (its `progress.ends_at` says when it ends). `?wait=N` (at most **60**
seconds: reverse proxies such as nginx cut a
request after 60 s by default) answers 200 once the job ended, or 202 after N seconds; a
longer job is polled with `GET /console/jobs/<job id>` (`?wait=` there too,
`?transcript=N` adds its last N transcript entries), its transcript is
`GET /console/jobs/<job id>/transcript` (a text file), `POST /console/jobs/<job id>/stop`
stops it, `GET /console/bulks/<id>` and `POST /console/bulks/<id>/stop` do it for a bulk
run. `GET /console/mappings/<id>/writers` says whether a job can run there, who else writes
now and which job holds the port. A refusal: 409 `unsupported` (`reason`: `kind`, `modbus`,
`read_only`, `stopped`) or `busy` (`job`: the id of the job that holds the port), 400
`validation` (`path`: the part that is wrong) or, for a bulk run, `invalid` (`rows`), 429 `limit`.
```bash
# run a saved sequence with its values, and wait up to 60 s for the result
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<item id>","mapping":"<id>","params":{"ipaddr":"10.0.0.7"}}' \
  "http://HOST:8080/api/v1/console/run?wait=60"
# the same on two boards at once, each with its own address
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<item id>","csv":"mapping,ipaddr\nboard-1,10.0.0.11\nboard-2,10.0.0.12"}' \
  http://HOST:8080/api/v1/console/run
# send a file with YMODEM (start loady on the device first), then follow it
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
  --data-binary @u-boot.itb \
  "http://HOST:8080/api/v1/console/transfers?mapping=<id>&protocol=ymodem&name=u-boot.itb"
curl -H "Authorization: Bearer $TOKEN" "http://HOST:8080/api/v1/console/transfers/<job id>?wait=30"
```
`POST /console/transfers` takes `protocol` `xmodem`, `xmodem-1k` or `ymodem` and the file as
the body (or a multipart form with `file` parts: several for YMODEM), 64 MB at most;
`POST /console/transfers/<job id>/cancel` cancels it.

**Bootloader environment** (API 1.10.0, feature `bootloader-env` — a **preview**: `GET
/info` lists it under `"preview"` too; [the user side](bootloader.md)): operator or admin tokens, or one with the scope
`bootenv-apply`. Profiles: `GET/POST /bootenv/profiles`, `GET/PUT/DELETE
/bootenv/profiles/<name>` (credentials REDACTED; a `PUT` that sends REDACTED keeps them;
`POST` with `"text"` or `"from_snapshot"`; admins). A board: `GET
/mappings/<id>/bootenv` (or `POST .../bootenv/pull`) reads it into a snapshot,
`GET/PUT/DELETE /mappings/<id>/bootenv/<name>` (also `.../bootenv/vars/<name>`, the only way for the names
`apply`, `factory`, `pull`, `default`, `vars`, `dirty` and `power-on` and for one with a `/`; a name
that is no strict name answers 400; the pages read with `POST .../vars/<name>/read`) one
variable,
`POST /mappings/<id>/bootenv/apply` a profile (`{"profile", "values", "mode": merge | exact |
factory, "method": auto | A | B | C, "verify": "reboot", "save": false, "reset": true |
false, "reset_first": true, "ack_unsaved": true, "new_board": true (admins), "force": true,
"ram_addr", "expect": {"serial#": ...}}`; a reset needs one set in the mapping's board
settings, and none is made after an unknown `saveenv` without `ack_unsaved`), a
text — a multipart form with
`file` and the same fields, a `text/plain` body with them in the query, or `"text"` in
JSON — written exactly as it is, without parameters (`"profile"` then names the profile whose profile-only options — method, protected variables, … — are used,
`"save_as_profile"` keeps it; a file is UTF-8) — or, with neither, the mapping's default
environment (a request that then carries something else — a misspelt field, `values`, another
`mode` than the default environment's — is refused, 400, and nothing is written);
`POST .../bootenv/factory` a factory reset. `GET/PUT/DELETE /mappings/<id>/bootenv/default`
the default environment (its difference with the last snapshot, `dirty` and
`power_on_pending` — a two-step reset's power-on request not answered yet — in `GET`; the
board stays); `GET/PUT /mappings/<id>/bootloader` (API 1.11.0, feature `bootloader-board`)
the mapping's board — its bootloader's `type` (`none`, `uboot` or `custom`) and the
connection settings every job on it uses: `options` (prompt, pacing, `autoboot`, `reset`,
`linux`, …), the `custom` templates and the `credentials` (REDACTED; sending REDACTED keeps
one, `""` clears it); `PUT` an admin's, a key left out takes its default; `GET` gives its
`rev`, and a `PUT` that sends it back (optional) is refused, 409 `changed` with the current
`rev`, when the board changed since. Every job on a
mapping of type `none` answers 409 `no_bootloader`; a profile of the other type than the
board, 400 (path `profile`).
`GET /bootenv/rows` gives every mapping's `{"type", "status", "dirty"}` at once (`status`:
`same` or `differs` — its newest snapshot against its default environment —, `unread`,
`no_default`, `problem` — the default can't be used, also before a snapshot —, `""` for
type `none`); `GET /bootenv/mappings` and
`/bootenv/defaults` have `"bootloader": {"type", "status"}` per mapping, and a profile's
`legacy_board` says it still carries 3.7's board settings (kept, not used);
`GET/PUT /bootenv/settings` the reset queue per PDU (`{"reset_queue": {"in_flight",
"gap_s", "wait_max_s"}}`; `PUT` an admin's; `GET` also lists the kept power-on requests —
the PDU's address for admins only —, `power_store_unreadable` and, for admins, the requests
under way per target); `POST` / `DELETE /mappings/<id>/bootenv/power-on` (an admin; a
deleted mapping's id too) sends a kept power-on request again now (the pinned request;
`{"use_current": true}`: the board settings' current one instead) or cancels it after checking
the board's power (`?token=` as shown) — 409 while the reset's own job still sends it;
`DELETE /bootenv/power-on/unreadable` (an admin) acknowledges a power-on store that could
not be parsed;
`DELETE /mappings/<id>/bootenv/dirty` (an admin) clears the unsaved-changes mark after a
reset. Snapshots: `GET
/bootenv/snapshots[?mapping=]`, `GET/DELETE /bootenv/snapshots/<id>`; `POST /bootenv/diff`
compares two sides (`{"snapshot"}`, `{"latest": mapping}`, `{"profile"}`, `{"default":
mapping}`, `{"vars"}`, `{"text"}`). Many boards: `POST /bootenv/apply-bulk` (`targets`,
`mappings` or a `csv` keyed by `mapping` or `serial#`). Every board operation answers
`202 {"job", "status_url", "status"}` (200 with `?wait=N` when it ended, at most 60 s);
`GET /bootenv/jobs/<id>` has its steps and `result.bootenv` (method, plan, probe, backup and
after snapshots, `verify` with the read-back's differences, `persistent`, warnings),
`.../transcript` and `.../stop` as for the console's jobs.
```bash
# provisioning: apply a text in exact mode with a token of the scope bootenv-apply
curl -X POST -H "Authorization: Bearer $TOKEN" -F file=@env.txt -F mode=exact \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
# apply a saved profile with this board's parameter values
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"profile": "factory", "values": {"serial": "A1234"}}' \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
# return a board to its default environment (an operator token)
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
```

## Assistant tokens

An assistant token (3.14.0; API 1.15.0, features `assistant-tokens`, `assistants` and, for the
acting tools at `/mcp`, `mcp-act`) is for a test rig, a script or an [AI assistant](ai-lab.md): it
reaches the lines it names, and there only what its rights allow. `GET /api/v1/info` tells it both,
under `caller.assistant_token`.

**Making them:** in the web UI (*Settings → Assistant tokens*) or with `/api/v1/assistant-tokens`,
which takes an admin token or the personal access token of an operator or admin. `GET` lists them,
`POST` makes one and answers `201` with the token, once; `GET`, `PATCH` and `DELETE /assistant-tokens/<id>` look
at one, change it (also `"paused": true`) and revoke it. The fields:

- `name`: 1 to 64 letters, digits, `.`, `_`, `-`;
- `lines`: a list of `m-<mapping id>` and `c-<CAN bus id>`, or `"*"` for all lines, also later ones;
- `rights`: `read`, `send`, `control` (DTR / RTS, BREAK), `run` (saved commands and sequences) and
  `restart`, each `free`, `ask` (a person agrees to each action first) or `no`; `read` is never `ask`,
  and each of the others needs it. Where `control` is `ask`, a saved sequence that switches DTR / RTS
  or sends a BREAK asks too;
- `expires_days` (30; `0`: never) and `act_hours` (`0`: no limit), after which it only reads. A token
  made or prolonged by another one ends no later than that one;
- `account`: `false` for a token that belongs to no account (admins).

One made over the REST API goes with the token it was made with, a personal access token, a named token
or the main one (`made_with` names it, the main one as `api-token`): when that one is revoked, replaced
or expires, the assistant tokens it made are revoked too, and while it doesn't work, they don't
either. The access token of an LDAP or SSO account that hasn't signed in for
`assistant_token_idle_days` makes none and changes no lines, rights or ends: `403` `resting`.

A `PATCH` is done whole or not at all, and ends what the token is doing at that moment. The answers about
one token have an `ETag`. Sent back as `If-Match` with `PATCH` or `DELETE`, it lets the call through only
while the token's lines, rights and ends are still those; otherwise nothing changes and the answer is
`412` `precondition_failed`. A pause doesn't change the `ETag`.

```bash
# a token for a test rig: one board, its reset and the saved sequences, for a year
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"rig-1","lines":["m-<id>"],"rights":{"read":"free","control":"free","run":"free"},
       "expires_days":365,"account":false}' http://HOST:8080/api/v1/assistant-tokens
```

**What it reaches,** on its own lines and nothing else:

| Right | Calls |
|---|---|
| `read` | `GET /mappings/<id>` and `/lines`; `GET /can/buses/<id>` with `/status`, `/ids`, `/frames`, `/diagnosis` and `/signals`; `GET /history/<line>` with `/sessions`, `/events`, `/export`, `/verify` and `/marks` |
| `send` | `POST /mappings/<id>/exchange`; `POST /can/buses/<id>/send`, and `GET` and `DELETE` of that job |
| `control` | `POST /mappings/<id>/lines` and `/break` |
| `run` | `POST /console/run` with a saved `item` on one `mapping`; the jobs it started itself: `GET /console/jobs/<job id>`, `/transcript`, `POST …/stop` |
| `restart` | `POST /mappings/<id>/restart`, `POST /can/buses/<id>/restart` |
| any but `read` | `POST` and `DELETE /assistants/reservations/<line>` |

Everything else answers `403`: lists of mappings, settings, WebSockets, and lines of others, whether
they exist or not.

**When an action can't go on now** the answer has `error`, `detail` and, where known, `holder` and
`retry_s` (also as `Retry-After`): `403` `paused`, `act_ended`, `denied` or `revoked`; `409`
`taken_over`, `reserved`, `kept_off`, `in_use`, `changed`, `waiting` or `unfinished` (half a command
[stands at the prompt](ai-lab.md#when-a-call-is-cut-off)); `429` `limit`; `400` `too_long` for more than a
person can look through ([what each means](ai-lab.md#when-a-call-is-refused)). A call that is ended after
it began is answered the same way, with `"sent": true` when something had gone out, and then without
`retry_s`: look at the device's output before you send again. `in_use` without `retry_s` means that
somebody's job runs on the line, or something else holds it; `detail` names it, and an approval doesn't
let the call through. `limit` also comes for a minute after a person's no on that line, for 10 minutes
after the third in a row, unless a person ends that sooner; noes to requests that waited together count
as one, and one from more than an hour ago doesn't count any more. A call whose right is `ask` waits up
to 45 seconds for a person. `waiting` means that nobody has answered yet (`left_s`: how long they still
can); the same call again goes on waiting, and what was asked is done only once.

**A reservation** keeps other assistant tokens off a line: `POST /assistants/reservations/<line>`
with `{"reason": "nightly test", "minutes": 60}` (120 when left out, at most 1440), `DELETE` gives
it back. It also ends 10 minutes after the token's last call on the line. Without one, each action
that was carried out holds the line for a minute. Other tokens are not bound by it. Where one of
them wrote to a serial device, an assistant token waits until 5 seconds after that.

**Looking after them** takes an operator or admin token, never an assistant token: `GET /assistants`
answers what waits for approval, who has which line, the last actions and, as `asks_paused`, which
token may ask for nothing on a line after a person's no (`token`, `line`, `line_name`, `until`, and
`noes`, how many there were in a row); `POST /assistants/approvals/<id>` takes `{"answer": "once"}`,
`"15min"` or `"no"` and, if you like, the `right` the request had when you read it: when another
answer has covered that meanwhile and `15min` would allow something else, nothing is allowed and the
answer is `409` `changed`. A request that has its answer gets `409` `answered` for 10 minutes, with
`answer`, `by`, `at`, `went` (whether anything went out; `null`: not known yet) and `outcome` (more
about it, such as `1344 of 4001 bytes went out`; empty when nothing more is known), then `404`.
`POST /assistants/pause` and `/assistants/resume` stop all assistant tokens and let them go on;
`DELETE /assistants/reservations/<line>` takes a line over; `PUT /assistants/kept-off/<line>` with
`{"hours": 8}` (`0`: until let on again) keeps them off it, `DELETE` lets them on and also ends an
`asks_paused` there.

---

**Next:** [Security](security.md) · **Related:** [Live and default settings](live-settings.md) · [Console commands and sequences](console.md) · [Traffic history](traffic-history.md)
