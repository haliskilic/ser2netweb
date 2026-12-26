---
title: "Modbus RTU↔TCP gateway and MQTT: overview"
description: "The Modbus gateway (several masters on one RTU bus), Modbus points on MQTT, in Home Assistant and on Sparkplug B, serial lines on MQTT: how ser2netweb behaves."
---

**🌐 [Türkçe](../tr/kilavuz/modbus-mqtt.md) · [English](modbus-mqtt.md)**

# Modbus and MQTT: overview

This page is the overview: how the Modbus RTU↔TCP gateway, Modbus points, MQTT and Sparkplug B behave. What is published and accepted, point by point, is in [MQTT, Modbus, Sparkplug B: reference](../MODBUS-MQTT.md).

- **Modbus gateway:** bridges Modbus/TCP masters to serial Modbus/RTU slaves —
  multiple masters, transaction serialization on the shared bus + transaction-id
  integrity, and a `0x0B` (gateway-timeout) exception when an RTU slave doesn't answer
  within the response timeout, which starts once the request has gone out on the line
  (set in the mapping form's *Data handling*: 1 s by default, 0.01–60 s). A reply ends when it is
  as long as its header says (after 50 ms of silence for function codes whose header
  doesn't size the reply: FC8, FC43, user-defined ones), so the latency of USB adapters
  and the Windows clock don't cut replies. A reply has to answer its
  request (the same function or its exception, the byte count of the quantity read, a
  write's echo), and after a request that got no reply in time the gateway waits until the
  line has been quiet for 250 ms (at most the response timeout) before it sends the next
  one, so a late reply is dropped, and the late slave logged, instead of being handed to
  the next master or poll point. A reply that comes even later can't be told from the next
  read's when both ask for the same function and size, so after an unanswered request the
  gateway makes such a read twice and takes only the second answer (a write is never sent
  twice: a second reply is waited for). A slave that is late again and again can still
  shift an answer: give it a longer response timeout. An RS-485 adapter that echoes what is
  sent is noticed at the first read, and its echo is not taken for a slave's reply to a
  write. If the first request after the port opens is a write of a single coil or register
  (FC5, FC6, FC22), the gateway reads that address once before it (FC1 or FC3) to find out;
  the slave may refuse that read. The echo can also be set by hand, and taken out of raw
  mappings too: [*Gateway settings*](../MODBUS-MQTT.md#gateway-settings) in the reference.
  Bytes that are not the reply are dropped and show up in
  the trace as `ser>drop`, in the console and in the hex view. A broadcast (unit 0) write
  (FC5/6/15/16/22) goes on the bus and is answered, after a 200 ms turnaround (at most the
  response timeout), with the echo a slave would send; a read of unit 0 gets `0x0B` at once
  without reaching the bus.
  If the serial port goes away (a USB adapter unplugged), masters get `0x0A` (gateway path
  unavailable) at once meanwhile (so does a request waiting for its reply at that moment)
  and the port is reopened like any mapping's (state `reconnecting`, device lost/back
  notifications). Masters are admitted like other
  clients (allowed IPs, max connections: 1 by default, priority IPs, kick-old-user); a **read-only**
  gateway answers every request that is not a read (writes such as FC5/6/15/16/22/23,
  diagnostics that restart or silence a slave, unknown function codes) with exception
  `0x01` without putting it on the bus, and a read request that is not exactly as long as
  its function says with `0x03`. A master that closed its connection while its request
  waits doesn't count towards max connections. Banner, open/close strings and `closeon` don't
  apply (they would break the Modbus framing).
  **Edge mode:** also polls coils and registers on an interval and publishes the decoded
  values to MQTT (bool, uint/int 16/32/64, float 32/64, text, a register's bit, scaling,
  word order: see Modbus points below); `"writable": true` points take values from MQTT
  (`<topic>/<point>/set`, one value for that point only: FC5 for a coil, FC6/FC16 for a
  holding register's own registers; a JSON list or other text gets `error: …` on
  `.../set/result`). A point on unit 0 is never read; a write to it is
  broadcast and not read back. The mapping form and the log warn about points on unit 0
  and on units 248–255, which a serial line reserves. **Read-only** refuses these writes
  too (`error: mapping is read-only`; a refused DCMD is logged), and the dashboard marks a
  mapping that takes MQTT writes with **CMD** (see Security: the broker decides who may
  send them). Points are read unit by unit, and each unit's health is followed: a unit
  that gives no reply to any of its points in 3 polls in a row (or whose serial port stays
  gone that long) is **offline**, logged once, and from then on polled with one point per
  cycle (each in turn), so it holds the bus for one response timeout per cycle; when it
  answers, all its points are read again. A slave exception (such as `0x02` for a register
  it doesn't have) is an answer; such a point is logged with its unit when it starts
  failing (at most once a minute) and when it reads again. Requests from Modbus/TCP
  masters are not affected, unless the gateway has a
  [pause for units that don't answer](../MODBUS-MQTT.md#units-that-dont-answer). Each unit's state is in the status (REST API) and `/metrics`,
  the dashboard names the units that stopped answering, the **Modbus unit stopped
  answering** notifications (and answering again; off until ticked) report them, and plain MQTT can
  publish it, retained, to `<topic>/unit<N>/status` (`online` / `offline`; **Publish each
  unit's state** in the mapping form; it keeps the last state while the mapping is
  stopped, so read it together with `<topic>/status`). Optionally as a **Sparkplug B**
  edge node with one device per Modbus unit (`unit1`, …): NBIRTH/NDEATH with `bdSeq`,
  DBIRTH/DDATA with `seq`, writes via DCMD, rebirth via NCMD. An offline unit gets a
  DDEATH and is left out of the births; when it answers again it gets a DBIRTH with the
  values just read (a point whose read fails is sent as null in a birth, not with its old
  value). Data goes out only after the session's NBIRTH and DBIRTHs, each metric is
  stamped with the time it was read, and a value that stays NaN is sent once. `bdSeq`
  (Int64) continues across restarts (`data/sparkplug-bdseq.json`), so a host can tell the
  Will of a session cut off by a power loss from the new session. DDATA keeps the metric
  datatypes (the specification only advises against them, and older Tahu hosts and simple
  consumers rely on them). A **primary host ID** (optional) makes the node follow that
  host application's STATE (Sparkplug 3.0 `spBv1.0/STATE/<id>`, or the older
  `STATE/<id>`): the births go out only while it is online, and when it goes offline the
  node sends NDEATH and reconnects to wait for it. There is one broker per mapping (no
  broker list to walk; a DNS name or a virtual IP in front of redundant brokers gives
  basic failover), and nothing is stored for a host that is away (no store and forward). A
  command is written once, when it is published: a retained `/set` that the broker sends
  again after a reconnect, a restart or a configuration save is ignored (and logged)
  unless **Re-apply a retained /set after every connect** is ticked; a retained Sparkplug
  NCMD/DCMD is always ignored, an empty message (clearing a retained one) is not a
  command, and a command published while ser2netweb is not connected is not delivered later.
- **Several masters on one line** (3.13.0, each off by default): a
  [pause for units that don't answer](../MODBUS-MQTT.md#units-that-dont-answer), so that a slave
  that is switched off doesn't hold up the others;
  [requests that go first](../MODBUS-MQTT.md#requests-that-go-first);
  [masters that speak RTU over TCP](../MODBUS-MQTT.md#masters-that-speak-rtu-over-tcp);
  [answers from memory](../MODBUS-MQTT.md#answers-from-memory) for registers read a moment ago.
  The **Modbus** tab of the mapping's History has
  [statistics per unit](../MODBUS-MQTT.md#statistics-per-unit).
- **Home Assistant** (3.13.0): **Announce to Home Assistant** makes the mapping, its Modbus units
  and points, or a serial line's last line appear there by MQTT discovery
  ([step by step](../use-cases/home-assistant.md)).
- **MQTT commands (edge mode):** writes from `/set` and Sparkplug DCMD are made one at a
  time, in the order they came, and take turns on the bus with the poll and the Modbus/TCP
  masters; the answers on `.../set/result` keep that order. At most 32 wait for the bus: a
  command beyond them gets `error: busy`, and one that waited more than 10 s for its turn
  is not written (`error: expired: …`); Sparkplug B has no such answers, so the points of a
  DCMD that were not written for either reason are sent in a DDATA with the value last read,
  and logged. A `/set` over 64 KiB gets `error: too large: …`; a
  Sparkplug NCMD/DCMD over 256 KiB, a DCMD with more metrics than its device has points and
  an NCMD with more than 64 are ignored, and what a command leaves out (metrics that are not
  writable points of the device, nulls) is logged in one line, at most once a minute. A
  rebirth asked for less than 2 s after the last births goes out once those 2 s are up. The
  broker's own limits (Mosquitto `message_size_limit`) and ACLs remain the first guard.
  Answers go out at QoS 1 (or the mapping's QoS if higher), as `/set` is subscribed. A
  `/set` may also be JSON, `{"value": 25, "id": "abc"}` (the id is optional: a string of up
  to 64 characters or an integer); its answer is JSON too, `{"id": "abc", "ok": true,
  "value": 25}` with the value read back from the device (null if it can't be read), or
  `{"id": "abc", "ok": false, "error": "…"}`, while a plain value keeps the plain `ok` /
  `error: …`. A unit that doesn't answer a write gives `error: no reply from unit N within
  T s`. Sparkplug B: after every DCMD to a writable point the point is read back and sent
  in a DDATA, changed or not (also when the write was refused, or the slave answered with
  an exception), so the host sees how it went (not for a point on unit 0 or a write-only
  one, which are never read back); a unit that did not answer gets no DDATA, and once it
  gives no reply to 3 polls in a row it goes offline (DDEATH). A point can limit what MQTT may write to it (optional, in the points
  JSON): `"min"` and `"max"` (in the point's own units, as published) and `"allowed": [0,
  1, 2]` (`[true]` for a coil that may only be switched on); a value outside them is
  refused before it reaches the bus (`error: 3000 is outside the range 0..1500 of
  'setpoint'`). They don't limit Modbus/TCP masters, and a v2.8 node (a fleet edit from
  one) or a downgrade drops them. `"poll": false` makes a writable point write-only, for a
  command register that can't be read: never polled, a write not read back. An integer
  type rounds a fraction (ties to even: `12.5` → 12) and the answer is still `ok`; the log
  line of the write names the raw value written (`raw value 12`). **Pulses:** a
  writable coil with `"pulse_ms": 500` (50–600000) is switched off again that long after
  MQTT switched it on, with a request of its own that takes its turn on the bus (polls
  and masters go on meanwhile); a mapping that stops during a pulse writes false at once,
  before it closes the port, and if false can't be written the log says the coil may
  still be ON. **Fail-safe outputs:** a writable point with `"safe_value"` and
  `"safe_after_s"` (1–86400) is written to that value once the broker connection (for a
  Sparkplug B node with a primary host: that host's STATE) has been away for that many
  seconds, also when it never comes after the mapping's start (an outage counts from its
  first loss and ends once the connection has stayed up for 10 s, or the longest
  `safe_after_s` of its points when that is less, so a broker that keeps dropping the client is away
  all along): once per outage (once more when a command changed the point in too short a
  connection in between), through
  the write queue and within the point's limits, tried again every 10 s if the unit does
  not answer, logged, shown on the dashboard and in the status (`safe`), and reported by
  the notification *Safe values written* when that is ticked; never by a read-only
  mapping. Without them ser2netweb writes no safe value by itself, and it can't write one
  when it is stopped or without power itself. For that, use a
  heartbeat: the host writes a counter to a holding register through `/set` (or a DCMD)
  every few seconds, and the PLC's own logic (a watchdog timer) puts its outputs in a safe
  state when the counter stops changing. A device's own communication-loss timeout alone
  won't do, as ser2netweb's polling keeps talking to it. Details of both:
  [docs/MODBUS-MQTT.md](../MODBUS-MQTT.md). Stopping the mapping (also a save, a restart or an
  import that changes it) answers every write before the MQTT connection closes: the one
  on the bus may finish (at most 2 s; else `error: cancelled: mapping stopped (sent,
  outcome unknown)` or `(not sent)`), the ones still waiting get `error: cancelled: mapping
  stopped`, and a command that comes meanwhile gets `error: mapping stopped`; the log
  says which were not made.
- **Modbus points (edge mode):** each point is `{"name", "unit", "fn", "address", "dtype",
  "scale", …}` in the points JSON of the mapping form, or with **Edit the points as
  fields** one box of fields per point (the JSON stays what the form saves; keys without a
  field, such as `"min"`, are kept). Types: `uint16`/`int16` (one register),
  `uint32`/`int32`/`float32` (two), `int64`/`uint64`/`float64` (four, written with FC16),
  `"string"` with its `"length"` in registers (two characters each; it ends at a NUL,
  trailing spaces are dropped), and `"bool"`: a coil or discrete input, or with `"bit":
  0–15` one bit of a holding or input register; strings and register bits are read-only.
  `"word_order"` says how the device lays out a value's bytes, for reads and writes:
  `"ABCD"` (the default, high register first), `"CDAB"` (low register first, the common
  "word swap" of 32-bit meters), `"BADC"` (each register's bytes swapped) or `"DCBA"`; a
  string's characters come high byte first (`"ABCD"`) or low byte first (`"BADC"`).
  Sparkplug B sends them as Int64, UInt64, Double, String and Boolean (the other types keep
  their datatypes). Values are checked when a mapping is edited (form, REST API, import,
  fleet edit): `"unit": "1"` and `"scale": "0.1"` count as numbers, `"writable": "false"`
  as false, and what can't be used (a scale that is not a number, a misspelt key such as
  `"adress"` in the form) is refused with a message naming the point; the form says where
  invalid JSON breaks (line and column) and keeps what was typed. The keys added in 2.9
  (`word_order`, `bit`, `length`, `min`, `max`, `allowed`, `poll`) are taken only with the
  right type; a stored value the gateway can't use (a hand edit) is ignored, the default
  used, with a warning in the mapping's log at start. **Read neighbouring
  points with one request** (off by default) reads a unit's points of one function that
  lie close together with one request (at most 125 registers or 2000 coils, with up to the
  given number of unused registers in between): 100 points at 9600 baud then take a
  fraction of a second instead of several seconds per poll. A block the slave refuses
  (exception 02 or 03) is read point by point from then on (logged once), and a block
  without a reply counts as no reply for each of its points. **Read these points now** in
  the edit form reads the points as typed (not saved) through the running gateway and
  shows their values; the status (REST API) lists each point's last value, when it was
  read and why the last read failed. **Unit map** (Modbus gateways, optional): `255=1,
  0=1` sends a master's requests for unit 255 and unit 0 to RTU unit 1 and answers them
  with the id the master sent (many masters address a gateway's device as 255 or 0).
  Retries are not added: a unit that stops answering is polled once per cycle (see
  above). A v2.8 node (a fleet edit from one) or a downgrade drops `word_order`, `bit`,
  `length`, `"poll": false` (a write-only point is polled there again), the block reads and
  the unit map, and its polling fails on the new types. Every topic, payload, write and
  Sparkplug B metric in tables, with a REST API example:
  [`docs/MODBUS-MQTT.md`](../MODBUS-MQTT.md).
- **MQTT publishing (optional):** publish each mapping's serial lines to an MQTT
  broker (host/port/topic/QoS/TLS/credentials) with a retained birth/death status:
  `<topic>/status` reads `online` after every connect to the broker (a reconnect too),
  and `offline` when the mapping stops or, as the Last-Will, when the broker loses the
  connection. With a blank client ID the broker can't tie a new connection to the one
  that broke, whose Will it may publish only after the new `online` (it waits up to 1.5 ×
  the 30 s keepalive), so `online` is sent once more 50 s after each connect. The
  connection is logged as it changes (connecting, connected, refused with the broker's
  reason, can't connect with the error — DNS, no answer, a TLS certificate — and lost; each
  problem once until it changes; when the broker keeps taking and dropping the client, from
  the third time on every 15 minutes), as is a subscription the broker refuses and the first
  failed publish to a topic. The mapping's status (`mqtt` in the REST API: state, broker,
  since, error, dropped messages) and `/metrics` carry it, and the dashboard shows
  **⚠ MQTT: no connection to …** with the reason. A base topic with `+` or `#` (no message
  can be published to it) keeps MQTT off for the mapping, with a log line. Edits (the
  mapping form, the REST API, an import, a cluster node's save) refuse such a base topic,
  a plain-format point name with `+`, `#` or the null character (`/` is fine), and a
  point whose topic the mapping already uses: `status`, `unit<N>/status` with the unit
  states on, or another point's `<point>/set` or `/set/result`. Two enabled mappings on
  the same broker (host:port) can't share an explicit client ID (the broker keeps one
  connection per ID), a Sparkplug B group and edge node ID, or a command topic — a `/set`
  (or a serial mapping's `<topic>/tx`) both would take, or one that the other publishes
  its data to. Mappings that only
  publish to the same topics (a shared base topic, whose `<topic>/status` then shows
  whichever connected last) are allowed, with a warning in the mapping's log when it
  starts. A config.json that already has such a clash keeps loading and running: start-up
  and each start of the mapping log it, and an edit of either mapping has to resolve it
  (or disable one of them); starting a disabled mapping that would clash with an enabled
  one (Start, a bulk start, the REST API, a cluster node) is refused with the reason, as for
  a shared serial port. Two ser2netweb installations can't see each other's mappings:
  give each its own topics and client IDs. Over **TLS**
  the broker's certificate must chain to a CA the system trusts — or, with a **CA
  certificate file** (PEM, or DER), to one in that file only — and name the broker host
  (a DNS name or an IP address); **Check the broker's host name** off accepts a
  certificate that doesn't (it must still come from a trusted CA). Every certificate in
  the CA file is trusted as it is: an intermediate CA, or a self-signed broker's own
  certificate, is enough. A **client
  certificate** (PEM; its key in its own file or in the same one, an encrypted key with
  its **password**) is presented to a broker that asks for one (mutual TLS, such as AWS
  IoT Core); the form never shows a stored key password (a blank field keeps it, *Remove
  the stored password* clears it). The mapping form and the REST API refuse files that
  can't be used; an
  import takes such a mapping with a warning, and a mapping whose files are gone keeps
  loading and runs without MQTT (logged, shown on the dashboard) — never in clear text.
  A relative path names a file in the data folder, as for a mapping's TLS files.
  In Docker put the files under `/data` (for example `/data/certs/`); the Windows service
  must be able to read them. While the
  broker is away, QoS 0 messages are lost (counted as dropped); at QoS 1/2 up to 10 000
  messages per mapping wait and go out after the reconnect — beyond that the newest are
  dropped (counted, logged once per outage) — and polled Modbus values keep only the
  latest value of each point instead (no burst of stale readings after an outage).
  Stopping or restarting a mapping waits at most 3 s for the broker to take its last
  message (`offline`, or a Sparkplug NDEATH; beyond that the Last-Will says the same),
  without holding up the other mappings or the UI. **MQTT version** (`mqtt.protocol`) is
  3.1.1 by default; with **5** the connection speaks MQTT 5 (paho-mqtt 1.6 and 2.x):
  **Clean start** (on by default; off, with a client ID and a **session expiry**, the
  broker keeps the subscriptions and delivers the QoS 1 commands that came while the
  connection was away — so leave it on unless you want exactly that), a **message expiry
  of retained data** (off by default: the broker stops handing out a retained line or
  value that long after it was published), and the broker's reason codes in the log and
  the status (`reason_code`: why it refused or ended the connection; `rejected`:
  publications it refused, with paho-mqtt 2.x). Sparkplug B on MQTT 5 always connects with
  clean start and no session, as its specification asks. **Retain the data** (plain format)
  publishes the serial lines and the polled Modbus values retained, so a subscriber that
  connects later (Home Assistant, Node-RED, Telegraf) gets the last one at once instead of
  waiting for the next poll or line (Sparkplug B never retains data, command results are
  not retained; to drop a retained value, publish an empty retained message to its
  topic). Modbus values are plain text by default; **Value format: JSON** publishes
  `{"value": 21.5, "ts": 1731400000123, "quality": "good"}` (`ts`: when it was read, in ms
  since the epoch; a bit is `true` / `false`, a NaN reading `null`), and once
  `{"value": null, …, "quality": "bad"}` for a point whose read fails or whose unit stops
  answering, until it reads again.
  Needs `paho-mqtt` (optional; the bridge runs normally without it). A line ends at **LF**
  (the default; a CR before it is left out), **CR** (scales, analyzers and other devices
  that end their records with CR; an LF next to it is left out) or **CR or LF**
  (`mqtt.line_end`); past 64 KiB without a line end the oldest bytes are dropped, and the
  log says so once. **Write messages on `<topic>/tx` to the device** (`mqtt.tx_enabled`,
  off by default) writes each message to the serial port as it is, in one piece between
  what TCP clients send, and answers on `<topic>/tx/result` (`ok` / `error: …`: read-only,
  too long, busy with 64 KiB waiting, port not open); a retained one is never written. A
  **poll string** (`options.poll_string`, with `\r \n \t \\ \xHH`) is sent every **poll
  interval** while the port is open and no TCP client is connected (or always, with **Also
  while a TCP client is connected**), so a device that only answers queries reaches MQTT, a
  trace or a UDP target without an external poller holding the TCP connection.

---

**Next:** [Install & run](install.md) · **Related:** [MQTT, Modbus, Sparkplug B](../MODBUS-MQTT.md) · [Use case: Modbus RTU↔TCP gateway with MQTT](../use-cases/modbus-gateway-mqtt.md) · [Use case: Home Assistant](../use-cases/home-assistant.md) · [Features](features.md)
