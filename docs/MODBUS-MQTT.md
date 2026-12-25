**🌐 [Türkçe](tr/MODBUS-MQTT.md) · [English](MODBUS-MQTT.md)**

# MQTT, Modbus points and Sparkplug B: reference

What a mapping publishes and takes on its MQTT broker, how Modbus points are read and
written, and how a Modbus gateway looks as a Sparkplug B edge node. The guide's
[Modbus and MQTT: overview](user-guide/modbus-mqtt.md) explains the behaviour around it
(unit health, write queue, limits on
writes); this page is the lookup table. MQTT needs the optional `paho-mqtt` package
(bundled in the standalone executables and the Docker image).

A mapping has one MQTT connection to one broker (**MQTT publishing** in the mapping form,
`mqtt` in `config.json` and the REST API). What goes over it depends on the mapping:

| Mapping | Payload format | What it publishes |
|---|---|---|
| raw / telnet / RFC 2217 (serial ↔ network) | plain | the device's lines; optionally takes writes on `<topic>/tx` |
| Modbus gateway with poll points (*edge mode*) | plain | one topic per point, commands on `<point>/set` |
| Modbus gateway with poll points | Sparkplug B | an edge node, one device per Modbus unit |

`<topic>` below is the mapping's **Base topic** (`mqtt.base_topic`). A serial ↔ serial
bridge has no MQTT, and nor does a Modbus gateway without poll points (both are logged as
settings that do nothing).

## MQTT version

The connection speaks MQTT 3.1.1 unless the mapping's **MQTT version** (`mqtt.protocol`) is
`"5"`. Topics, payloads and commands are the same with both; MQTT 5 adds:

| Setting | `config.json` | What it does | Default |
|---|---|---|---|
| **Clean start** | `mqtt.clean_start` | on: the broker begins a new session at every connect. Off (needs a **Client ID** and a session expiry to be of use): the broker keeps the session — the subscriptions and the QoS 1 messages for them — while the connection is away | on |
| **Session expiry (s)** | `mqtt.session_expiry_s` | how long the broker keeps the session after the connection ends; 0: not at all | 0 |
| **Message expiry of retained data (s)** | `mqtt.message_expiry_s` | retained lines and values (**Retain the data**) carry this message expiry: the broker stops handing one out that long after it was published, so a subscriber that connects later does not take a stale value for a current one. Not on `<topic>/status`, the units' states or command answers. 0: never | 0 |

- With clean start off, a `/set` (or a `<topic>/tx`) that another client published at QoS 1
  while the gateway was away is delivered, and written, when it connects again — up to
  the session expiry later. Leave clean start on unless that is what you want; a publisher
  can bound it with a message expiry of its own.
- The broker's reason codes are named in the mapping's log and kept in its status
  (`status.mqtt`): `reason_code` is the code of the CONNACK that refused the connection or
  of the DISCONNECT the broker ended it with (`Not authorized (reason code 0x87)`,
  `Session taken over (reason code 0x8E)`), a refused subscription is logged with its
  reason, and `rejected` counts the QoS 1/2 publications the broker answered with a
  failure (not authorized, quota exceeded; each reason is logged once per connection).
- Sparkplug B on MQTT 5 always connects with clean start and session expiry 0, as the
  Sparkplug 3.0 specification asks; the two settings are then not used, and nothing is
  retained, so nor is the message expiry.
- paho-mqtt 1.6 speaks MQTT 5 too, but does not report why the broker refused a
  publication or sent a DISCONNECT (the log then says the connection was lost); paho-mqtt
  2.x does. MQTT 5's request / response properties (response topic, correlation data),
  topic aliases and shared subscriptions are not used.
- The three settings do nothing with MQTT 3.1.1 (the form and the log say so).

## Plain topics

| Topic | Payload | Retained | QoS |
|---|---|---|---|
| `<topic>/status` | `online` after every connect; `offline` as the Last Will and when the mapping stops | yes | the mapping's |
| `<topic>` (serial mappings) | one line of what the device sent, without its line end (**Line end**: LF, CR or either; empty lines are not sent) | with **Retain the data** | the mapping's |
| `<topic>/tx` (serial, with **Write messages on `<topic>/tx`**) | taken: written to the serial port as it is, in one piece between TCP clients' data | — (a retained copy is ignored) | — |
| `<topic>/tx/result` | `ok` once the port took it, or `error: …` (read-only, too long, busy, the port not open) | no | the mapping's |
| `<topic>/<point>` (Modbus) | the value read, at every poll (see *Values*) | with **Retain the data** | the mapping's |
| `<topic>/<point>/set` (writable points) | taken: a value to write (see *Writes*) | — (a retained copy is ignored unless **Re-apply a retained /set after every connect**) | subscribed at 1 |
| `<topic>/<point>/set/result` | the answer to each `/set`, in the order they came | no | 1, or the mapping's if higher |
| `<topic>/unit<N>/status` (with **Publish each unit's state** or **Announce to Home Assistant**) | `online` / `offline` for each polled unit, on every change and after each connect | yes | the mapping's |

A unit goes `offline` when it gave no reply to any of its points in 3 polls in a row (or
its serial port stayed gone that long); it keeps the last state while the mapping is
stopped, so read it together with `<topic>/status`.

Rules an edit checks (form, REST API, import, fleet edit): the base topic and point names
can't hold `+`, `#` or a null character; no point may be named `status` or so that its
topic is another point's `/set` or `/set/result` (or, with unit states on, `unit<N>/status`);
two enabled mappings on one broker can't share a command topic, a client ID or a Sparkplug
B edge node. A stored mapping that breaks one still loads, with a warning at start-up.

## Modbus points

Each point is one object in the mapping form's points JSON (or a row with **Edit the
points as fields**):

| Key | Meaning | Default |
|---|---|---|
| `name` | the point's name: its topic below `<topic>`, its Sparkplug metric | required |
| `unit` | the RTU slave address, 1–247 (0 = broadcast: written, never read; 248–255, which a serial line reserves, are warned about) | 1 |
| `fn` | 1 coils, 2 discrete inputs, 3 holding registers, 4 input registers | 3 |
| `address` | the first coil / register, **0-based** as on the wire (register 40001 is `"fn": 3, "address": 0`) | 0 |
| `dtype` | `uint16`, `int16` (1 register); `uint32`, `int32`, `float32` (2); `uint64`, `int64`, `float64` (4); `string` (`length` registers); `bool` (a coil, a discrete input, or one `bit` of a register) | `uint16` |
| `word_order` | how the device lays out a value's bytes: `ABCD` (high register first, the Modbus convention), `CDAB` (low register first: the "word swap" of many meters), `BADC`, `DCBA`; a string: `ABCD` or `BADC` | `ABCD` |
| `bit` | with `"dtype": "bool"` on fn 3 or 4: which bit, 0 (least significant) to 15 | — |
| `length` | a `string`'s registers, 1–125 (two characters each; it ends at a NUL, trailing spaces are dropped) | — |
| `scale` | published value = raw × scale (0 or 1: not scaled) | 1 |
| `writable` | MQTT may write it (coils and holding registers; not a string, not a bit) | false |
| `min`, `max`, `allowed` | what MQTT may write (in the point's units, as published); a write outside them is refused | no limit |
| `poll` | `false`: a write-only point (a command register), never polled, a write not read back (its address is read only to [notice an adapter that echoes](user-guide/modbus-mqtt.md)) | true |
| `pulse_ms` | a writable coil: a write of true is followed by a write of false this many milliseconds later, 50–600000 (see *Pulses*) | — |
| `safe_value`, `safe_after_s` | a writable point: the value written once the broker (or the Sparkplug primary host) has been away for that many seconds, 1–86400 (see *Safe values*) | — |
| `unit_of_measurement`, `device_class`, `state_class` | for Home Assistant only (see *Home Assistant*): `°C`, `temperature`, `measurement` | — |

```json
[
  {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32", "word_order": "CDAB"},
  {"name": "energy_wh",   "unit": 1, "fn": 3, "address": 100, "dtype": "uint64"},
  {"name": "alarm",       "unit": 1, "fn": 3, "address": 20, "dtype": "bool", "bit": 3},
  {"name": "setpoint",    "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
   "writable": true, "min": 5, "max": 80},
  {"name": "pump",        "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": true}
]
```

**Read these points now** (in the form of a running gateway) reads the points as typed,
without saving or publishing them. **Read neighbouring points with one request** (block
reads, off by default) reads a unit's points of one function that lie close together with
one request (at most 125 registers or 2000 coils, with up to the given number of unused
registers between two points).

## Values

| `mqtt.value_format` | Payload of `<topic>/<point>` |
|---|---|
| `text` (default) | the value alone: `1` / `0` for a bit, an integer as digits, a float as Python writes it (`21.5`; a scale can give `1.2000000000000002`), a string as it is |
| `json` | `{"value": 21.5, "ts": 1767225600000, "quality": "good"}`: `ts` is the read time in ms since the epoch, a bit is `true` / `false`, NaN or infinity is `null` |

A read that fails publishes nothing with `text`; with `json`, the point (and every point of
a unit that went offline) is published once with `"value": null, "quality": "bad"`
(once more after a reconnect to the broker while it still fails, with QoS 0), then again
when it reads.

## Writes

A message on `<topic>/<point>/set` writes that one point, and its answer goes to
`<topic>/<point>/set/result`:

| Point | Payload | Modbus request |
|---|---|---|
| coil (fn 1) | `1` / `0`, `true` / `false`, `on` / `off` | FC5 |
| holding register, 16-bit type | a number: `42`, `-3`, `0x2A`, `21.5`, `2.15e1` (an integer type rounds a fraction, ties to even) | FC6 |
| holding register, 32- or 64-bit type | a number, encoded as the point's type and word order | FC16 (its own registers) |
| JSON request | `{"value": 21.5, "id": "abc"}` (`id`: optional, text of up to 64 characters or an integer) | as above |

| Answer | When |
|---|---|
| `ok` | written; the point is read back and published |
| `error: …` | refused or failed: `mapping is read-only`, `busy` (32 writes wait already), `expired: …` (waited more than 10 s for the bus), `too large: …` (over 64 KiB), outside `min` / `max` / `allowed`, a slave exception, `no reply from unit N within T s` |
| `{"id": "abc", "ok": true, "value": 21.5}` | a JSON request that was written (`value`: read back, `null` if it can't be) |
| `{"id": "abc", "ok": false, "error": "…"}` | a JSON request that wasn't |

The value is in the point's own units: with `"scale": 0.1`, `/set` `21.5` writes the raw
register value 215. A JSON list or any other text is refused (`error: not a number: …`): a
command writes the point it was sent to, nothing more. A write to a point on unit 0 is a
broadcast to every slave and is not read back. Writes are made one at a time, in the order
they came, between the polls and the Modbus/TCP masters' requests.

## Pulses

A writable coil with `"pulse_ms": 500` is a push button: a write of true (a `/set`, a
Sparkplug DCMD) is followed, 500 ms after the slave acknowledged it, by a write of false.

```json
{"name": "start", "unit": 2, "fn": 1, "address": 8, "dtype": "bool", "writable": true, "pulse_ms": 500}
```

- The second write is a request of its own (FC5), which takes its turn on the bus like any
  other: polls, other writes and the Modbus/TCP masters go on during the pulse, and on a
  busy or slow line the coil stays on for the pulse plus the wait for the bus.
- The `/set` is answered (`ok`) and the coil read back and published (`1`) when it is
  switched on; the value is published again (`0`) once it is off.
- A second true during the pulse starts it over (one false follows, a whole pulse after
  it, also when the first pulse ends while the second true is on the bus); a false ends
  it.
- A mapping that stops, restarts or is saved during a pulse writes false at once, before
  it closes the serial port. A write of true whose reply did not come (but whose request
  went out) is followed by false all the same.
- A false that can't be written (the unit does not answer, the serial port is down) is
  tried again: three times half a second apart, then every 10 s until it is written (the
  log says after the third try that the coil may still be ON, and when it is written). A
  stop gives it three more tries, half a second apart (at most 10 s for all the pulses
  under way), and the log names a coil that may still be ON.
- It can't help when the service is killed or the machine loses power during a pulse:
  where that matters, let the device time the pulse itself.
- Modbus/TCP masters writing the coil are not affected, like the write limits.

## Safe values

A writable point with `safe_value` and `safe_after_s` is written to that value when
nobody can command it any more:

```json
{"name": "setpoint", "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
 "writable": true, "min": 5, "max": 80, "safe_value": 20, "safe_after_s": 60},
{"name": "pump", "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": true,
 "safe_value": false, "safe_after_s": 30}
```

- "Nobody" is the broker connection: once it has been lost for `safe_after_s` seconds, the
  point is written. A Sparkplug B node with a **primary host ID** goes by that host
  instead: its STATE saying offline, or the broker connection lost, for that long. A
  connection that breaks without a word (a cable pulled, a router gone) is noticed by the
  MQTT keepalive (30 s), up to a minute later; the time counts from then.
- An outage counts from its first loss. A connection that comes back ends it once it has
  stayed up for 10 s (or for the longest `safe_after_s` of the mapping's points, when
  that is less); a broker that takes the client and drops it again sooner (another client
  with the same client ID, an authorization plugin, a broker in a crash loop) is away all
  along. No safe value is written while the connection is up: a point whose time comes
  then is written when it drops again.
- The time also runs from the mapping's start: a gateway that starts (or is saved, which
  restarts it) and does not reach its broker, or does not see its primary host online,
  within `safe_after_s` writes the safe values.
- Each point is written once per outage (once more when a command changed it in a connection
  too short to end the outage: `safe_after_s` after the next loss), in its turn in the write queue (read back like
  any write). The value has to be one the point takes: of its type and range (after the
  scale) and within its `min` / `max` / `allowed` (an edit refuses another; a stored one is
  not used, with a warning in the log at start). A write that fails (the unit does
  not answer, the port is down) is tried again every 10 s until it works or the broker is
  back (for good, see above). Back in time: nothing is written. Afterwards the point keeps the safe value until
  a command changes it.
- It is logged (`wrote 'setpoint' = 20 (… from its safe value: no broker for 60 s)`), shown
  on the dashboard and in the status (`status.safe`: `state` ok / waiting / applied,
  `since`, and per point `written`, `error`), and the notification **Safe values written**
  (`safe_values`, off unless ticked in Settings → Notifications) reports it.
- A read-only mapping never writes one (its log says so at start).
- A coil with `pulse_ms` can only have the safe value false.
- What it can't see: a broker that is connected while the application behind it is not
  (plain MQTT has no such signal; Sparkplug's primary host does), and ser2netweb itself
  being stopped or without power. For those, keep a heartbeat register and the PLC's own
  watchdog (the guide's *MQTT commands* under [*Modbus and MQTT*](user-guide/modbus-mqtt.md)).

## Sparkplug B

With **Payload format** *Sparkplug B (edge node)* the gateway is an edge node (Sparkplug
3.0 topic namespace `spBv1.0`); the base topic is not used for its data, but a mapping
with MQTT on still needs one.

| Sparkplug | ser2netweb |
|---|---|
| group ID | **Sparkplug group ID** (`mqtt.sparkplug_group_id`), default `ser2net` |
| edge node ID | **Sparkplug edge node ID**, or the mapping's name with `/`, `+`, `#`, spaces and control characters made `_` |
| device | one per Modbus unit with poll points: `unit<N>` (`unit1`, …) |
| metric | a point, by its name (no aliases) |
| datatype | `uint16` UInt16, `int16` Int16, `uint32` UInt32, `int32` Int32, `uint64` UInt64, `int64` Int64, `float32` Float, `float64` Double, `string` String, `bool` Boolean; a scaled number (scale other than 0 or 1) is Double |
| node metrics | `bdSeq` (Int64) and `Node Control/Rebirth` (Boolean) |

| Topic | What |
|---|---|
| `spBv1.0/<group>/NBIRTH/<node>` | after every connect, with `bdSeq` (seq 0) |
| `spBv1.0/<group>/NDEATH/<node>` | the Last Will (QoS 1), and when the mapping stops |
| `spBv1.0/<group>/DBIRTH/<node>/unit<N>` | after the NBIRTH, every point of the unit (last value or null); again when an offline unit answers |
| `spBv1.0/<group>/DDATA/<node>/unit<N>` | each poll, the points whose value changed (report by exception), QoS 0, each stamped with its read time |
| `spBv1.0/<group>/DDEATH/<node>/unit<N>` | a unit that stopped answering (3 polls) |
| `spBv1.0/<group>/DCMD/<node>/unit<N>` | taken: a metric named like a writable point of that unit is written; the point is read back and sent in a DDATA, changed or not |
| `spBv1.0/<group>/NCMD/<node>` | taken: `Node Control/Rebirth` = true sends the births again (at most every 2 s) |
| `spBv1.0/STATE/<host id>` (and the older `STATE/<host id>`) | with **Sparkplug primary host ID**: births only while that host says online |

`bdSeq` counts on across restarts (`data/sparkplug-bdseq.json`). Sparkplug data and
commands are never retained; a retained NCMD / DCMD is ignored.

## Home Assistant

With **Announce to Home Assistant** (`mqtt.ha_discovery`, off by default; since 3.13.0) a
plain-format mapping describes itself by Home Assistant's MQTT discovery. The use case
[Modbus devices and serial lines in Home Assistant](use-cases/home-assistant.md) goes through it
step by step.

| Topic | Payload | Retained | QoS |
|---|---|---|---|
| `<prefix>/device/<instance id>_<mapping id>/config` | the mapping's device: its connection, a serial line's last line | yes | 1 |
| `<prefix>/device/<instance id>_<mapping id>_u<N>/config` | a Modbus unit's device: whether it answers, and its points | yes | 1 |
| `<prefix>/status` | taken: `online` (Home Assistant has started) has both sent again after 1–5 s | — | subscribed at 1 |

`<prefix>` is `mqtt.ha_prefix` (`homeassistant`); the base topic can't be the prefix itself. An
entity's id is made of the instance's id, the mapping's id, the unit and the point's name. Home
Assistant reads the topics above and writes to `<topic>/<point>/set`; nothing else is added, but
that the units' states are published as with `mqtt.unit_status`. What was announced is kept in
`data/ha-discovery.json` and taken back once it is no longer wanted. Not with Sparkplug B.

## Gateway settings

What the gateway does on the serial line besides converting requests. Every setting is
optional; as it is after an upgrade, the gateway behaves as before.

### The adapter's echo

Many two-wire RS-485 adapters return every byte they send. On a gateway that echo looks
exactly like a slave's reply to a write of one coil or register, so it must not be taken for
one. **The adapter returns what is sent (echo)** in the mapping's *Serial line* section, under
*RS-485* (`serial.advanced.local_echo`):

| Value | Modbus gateway | Any other mapping |
|---|---|---|
| **Automatic** (`auto`, the default) | the gateway notices the echo at the first read; if the first request is a write of one coil or register, it reads that address once before it | the echo is passed on, as before |
| **Yes** (`on`) | each request's copy is taken off from the first request on, without that extra read; also for diagnostics (FC8) | one copy of what is written is taken out before clients, the console, MQTT or the other port get the data |
| **No** (`off`) | nothing is looked for: use it when the extra read before a write is not wanted and the adapter has no echo | the echo is passed on |

With an echo, the dashboard says *the adapter echoes what is sent* under the mapping's state
(`echo` in the status), and the trace has it as `ser>echo`. The traffic history keeps the echo
and names it; replays, decoded Modbus frames and AI assistants leave it out. A setting that
doesn't match the adapter is logged: with **Yes** and no echo, single writes get exception `0x0B`; with **No**
and an echo, a write to an absent slave is reported as done.

Limits of **Yes** outside a gateway: nothing tells the echo from a device that happens to send
the same bytes, so a device that answers with exactly what it was sent, on an adapter without
an echo or when that echo was lost, loses that answer. Each write takes out one copy at most,
looked for until half a second after the bytes have gone out, or a tenth of a second when
something else is written meanwhile: a later echo is passed on. An echo that arrives damaged is
passed on, and the next ones are found again; of writes shorter than four bytes, some echoes
after it may be passed on too. Each port of a serial-to-serial mapping
has its own setting.

### Units that don't answer

The line carries one request at a time, so each request for a slave that is switched off holds
up everybody else for the response timeout. **Pause for a unit that doesn't answer (s)** in
*Data handling* (`options.modbus_holdoff_s`, 1–600; 0, the default, is off) limits that: once
three requests in a row for a unit got no reply, whoever sent them, masters get exception `0x0B`
for that unit at once, for this many seconds, without the line being used. The next request
after that asks the unit again; no reply begins the next pause, any reply (a slave's own
exception too) ends it. Writes from MQTT, the off-write of a pulse, safe values, the poll and
broadcasts always go out.

The dashboard names the paused units, the log says when a pause begins and ends, and the
status has `held_until` and `held_requests` for each unit in `units`, where with this setting
the units that only masters ask are listed too (`"polled": false`) once they have answered.
`/metrics` has `ser2net_modbus_unit_held_off` and `ser2net_modbus_unit_held_requests_total`.

Limits: a slow slave that answers only now and then is paused too although it lives; give it a
longer response timeout first. A master's write to a paused unit is refused (`0x0B`) without
being tried. A paused unit that comes back is noticed only at the end of the pause, or earlier
by the poll or an MQTT write.

### Requests that go first

Requests wait for the line in the order they came. With several masters a write can so wait
behind a read of each of them. **Requests that go first** in *Data handling*
(`options.modbus_urgent`) lets some go ahead of the others that wait:

| Value | Goes first |
|---|---|
| **None** (`""`, the default) | nothing: in the order they come |
| **Writes** (`writes`) | every request that is not a read: a master's, a write from MQTT or Sparkplug B, a pulse's off-write, a safe value (not the read-back after it) |
| **Those of high-priority masters** (`priority-masters`) | the requests of masters from the **High-priority client IPs** (`network.priority_client_ips`), reads too |
| **Both** (`both`) | either |

After four such requests in a row one of the others gets its turn, so polling goes on. The
status shows whether the setting is needed: `bus.wait_ms` and `bus.wait_max_ms` are the median
and the longest time a request waited for the line in the last minute.

Limits: a request on the line is never cut short, so an urgent one still waits for it, for a
silent slave up to the response timeout (see *Units that don't answer*). With polling alone, or
one master, nothing is gained. A master that sends its requests one after the other over one
connection gets them answered in that order.

### Masters that speak RTU over TCP

Some software sends RTU frames with their CRC over the network (Home Assistant's
`rtuovertcp`, programs made for a serial device server). **Masters speak** in *Data handling*
(`options.modbus_client_framing`):

| Value | Masters |
|---|---|
| **Modbus/TCP** (`tcp`, the default) | Modbus/TCP only |
| **RTU over TCP** (`rtu`) | RTU frames with their CRC only |
| **Either** (`auto`) | told for each connection by its first request, then kept |

Both kinds use the line side by side; the unit map, read-only, the exceptions the gateway
gives (`0x0B` for a slave that doesn't answer, `0x0A` while the port is gone) and everything
else are the same. A broadcast gets no answer over RTU, as on a serial line. A frame with a
wrong CRC ends the connection. The log says when a master speaks RTU, and the traffic
history's session has `framing` `rtu`; a **Modbus/TCP** gateway that gets RTU frames says so in
its log.

Limits: RTU has no transaction id, so a master that gives up and asks again could take the late
answer for the new one. The gateway therefore doesn't send an answer once something newer has
come from that master; the request was carried out all the same: the log says what became of each
write that went to the unit (reads, and writes that never went out, are logged once a minute), and the end of the master's session counts such answers (`unsent`). Set the master's timeout
longer than the gateway's response timeout, and add the time it waits for the other masters. A
master that sends requests without waiting for the answers gets only the last one's this way:
it has to wait for each answer, or use Modbus/TCP. A request with a function code whose length is not
known ends when the master pauses for 50 ms: send no other request right behind it. With
**Either**, a first request that could still become an RTU one is waited for, and the connection
is dropped if it is not whole after 3 s; a Modbus/TCP connection whose first bytes read as an
RTU request (about one in 65,536) or as the beginning of one (for instance transaction id 16 to
unit 12) is so misread or dropped once. For a very short first request (FC7, FC11, FC17, and
partly FC24 or a user-defined one) that happens with every transaction id whose low byte is 22
or 23, whatever the unit. Choose **Modbus/TCP** when no master speaks RTU. RTU over UDP is not supported.

### Answers from memory

When a SCADA system, Home Assistant and a logger read the same registers, each read takes its
turn on the line. With **Use an answer again for (ms)** in *Data handling*
(`options.modbus_cache_ms`, 50–60000; 0, the default, is off) a master that reads coils, inputs
or registers (FC1–FC4) which were read less than this long ago, by another master or by the
poll, gets that answer at once, without the line. Equal requests that wait for the line at the
same time share one answer.

- An answer is taken from one earlier reply that holds everything asked for, never put together
  from several, so a 32-bit value never mixes two readings.
- Any request to the unit that is not a read (a master's write, one from MQTT, a pulse, a safe
  value) drops what is kept for it, whatever its outcome; a broadcast, or the port opened again,
  drops everything.
- Exceptions and missing replies are not kept, and nothing older than the time set is ever
  given: such a read goes to the slave, and gets `0x0B` if it doesn't answer.
- The poll, the read-back after an MQTT write and **Read these points now** always ask the slave.

`bus.from_memory` in the status and `ser2net_modbus_from_memory_total` in `/metrics` count the
reads answered this way; the traffic history has no record of them, as nothing was on the line
(the master's session says how many there were).

Limits: a master can get a value as old as the time set, so choose less than its control loop
needs. Leave it off for registers that change when they are read (counters that reset, alarm
latches): a second master would not notice, and the first would get the value twice. A write on
a panel or by another device on the line is not seen by the gateway.

### Statistics per unit

Which slave, or which cable, is the bad one? The **Modbus** tab of a gateway's *History* panel
(the row's **History** button) lists what became of the requests on the line, per unit, the
worst first: good replies, exceptions by code, requests without a reply, damaged replies (cut
short, a wrong CRC, or an answer to something else: often the cable, the termination, or two
devices with one address), replies that came after the response timeout, and the response time.
Above it: how busy the line was in the last minute, how long requests waited for it and, with
*Answers from memory*, how many were answered so. **Start counting afresh** (operators) sets
the table back to zero, for instance after changing a cable.

The units are the ones on the line, after the unit map, polled or not. Those that have not
answered once share the row *never answered*, so a master that scans all ids doesn't fill the
table. Requests answered without the line, broadcasts, and a request cut off when the port went
away are not counted.

The same numbers are in `GET /api/v1/status` (`bus`) and in `/metrics`:

| Metric | What |
|---|---|
| `ser2net_modbus_requests_total{unit,result}` | requests by result: `ok`, `exception`, `no-reply`, `damaged` |
| `ser2net_modbus_exceptions_total{unit,code}` | exception replies by code |
| `ser2net_modbus_late_replies_total{unit}` | replies after the response timeout |
| `ser2net_modbus_response_seconds{unit}` | a histogram of the response times, 10 ms to 5 s |
| `ser2net_modbus_bus_busy_seconds_total` | how long the line was in use |

Limits: the times are as seen here, from the end of the request to the end of the reply; a USB
adapter adds up to 16 ms. The numbers are kept in memory: they start again with the mapping.

## A Modbus gateway over the REST API

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://ser2netweb.example.com:8080/api/v1/mappings -d '{
  "name": "line-3-plc",
  "serial": {"port": "/dev/ttyUSB0", "baudrate": 19200, "parity": "E"},
  "network": {"mode": "server", "protocol": "modbus", "bind_ip": "0.0.0.0", "port": 1502},
  "options": {"modbus_response_timeout_s": 0.5, "modbus_unit_map": {"255": 1}},
  "mqtt": {"enabled": true, "host": "broker.example.com", "port": 8883, "tls": true,
           "username": "line3", "password": "change-me", "base_topic": "plant/line3",
           "qos": 1, "value_format": "json", "unit_status": true},
  "modbus_poll": {"interval_s": 5, "points": [
    {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32"},
    {"name": "setpoint", "unit": 1, "fn": 3, "address": 10, "dtype": "int16",
     "scale": 0.1, "writable": true, "min": 5, "max": 80}]}
}'
```

For Sparkplug B add `"payload_format": "sparkplug_b"` (and optionally
`"sparkplug_group_id"`, `"sparkplug_node_id"`, `"sparkplug_primary_host_id"`) to `mqtt`.
For Home Assistant add `"ha_discovery": true` (and optionally `"ha_prefix"`).
For MQTT 5 add `"protocol": "5"` (and optionally `"clean_start"`, `"session_expiry_s"`,
`"message_expiry_s"`).
`GET /api/v1/openapi.json` lists every field with its default; `GET /api/v1/status` gives
each point's last value, when it was read and why its last read failed, each unit's state,
the MQTT connection's state and the safe values' (`safe`).

## Limits

- One broker per mapping, no broker list to walk; nothing is stored while the broker or
  the Sparkplug primary host is away (no store and forward). A command published while
  ser2netweb is not connected is not delivered later, with two exceptions you turn on
  yourself: a kept MQTT 5 session (**Clean start** off, see *MQTT version*) and a retained
  `/set` with **Re-apply a retained /set after every connect**.
- Plain values are published at every poll, changed or not; only Sparkplug B reports by
  exception.
- A text float is Python's shortest repr of the scaled value, not rounded to the device's
  precision (`1.2000000000000002`): round it in the consumer, or use an unscaled point.
- A safe value is written only for a point that has one (*Safe values*), and only while
  ser2netweb runs: for anything that must hold when the gateway itself is gone, use a
  heartbeat register and the PLC's own watchdog (the guide's *MQTT commands* under
  [*Modbus and MQTT*](user-guide/modbus-mqtt.md)).
- `min`, `max`, `allowed` and `pulse_ms` apply to MQTT only, not to Modbus/TCP masters.
- Strings and register bits are read-only; a write goes to a single point (FC5, FC6 or
  FC16), never to a range.
- Who may write is up to the broker: allow only trusted clients to publish to
  `<topic>/+/set`, `<topic>/tx` and the node's NCMD / DCMD topics, and use TLS and a
  username (the dashboard marks a mapping that takes MQTT writes with **CMD**).
- A 2.8 node (a fleet edit from one) or going back to 2.8 drops `word_order`, `bit`,
  `length`, `min`, `max`, `allowed`, `poll`, the block reads, the unit map, the JSON
  values, the unit states and the MQTT TLS files, and 2.8 can't poll the new types.
- A 3.0 node (a fleet edit from one keeps them; its own mappings can't have them) or
  going back to 3.0 drops `mqtt.protocol`, `clean_start`, `session_expiry_s`,
  `message_expiry_s` and the points' `pulse_ms`, `safe_value` and `safe_after_s`: the
  mapping then speaks MQTT 3.1.1, a pulsed coil stays on when it is written true, and no
  safe value is written.
- A 3.12 node (a fleet edit from one keeps them) or going back to 3.12 drops
  `mqtt.ha_discovery`, `ha_prefix` and the points' `unit_of_measurement`, `device_class` and
  `state_class`; what Home Assistant got stays at the broker, so switch discovery off first.
