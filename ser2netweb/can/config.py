"""The settings of a CAN bus (config.json: can_buses), read and written the way the rest of
config.json is (ser2netweb.config): every key optional, a value of the wrong type read as
the setting's type where that needs no guess, else its default, with a note; keys this
release does not know are left out, with a note. Nothing read from config.json is refused:
CanBusConfig.validate_input() checks an edit (the UI, the REST API, an import) only."""
from __future__ import annotations

import dataclasses
import importlib.util
import json
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import ipaddress
import sys

from ..config import (_ONLY_TRUE, _PROTECTIVE, ConfigError, FieldNote, _hints, _mapping_id_from,
                      _new_id, _read_fields, _section, _shown, bind_ip_problem, canonical_ip,
                      client_networks, udp_target, unstorable_text, valid_mapping_id)
from ..i18n import _
from .backend import TDC_MAX, TDC_MODES, BusSettings, default_backend
from .frame import CAN_EFF_FLAG, FD_LENGTHS, parse_id

BACKENDS = ("auto", "socketcan", "pythoncan", "sim")
CAN_BUSES_MAX = 32
NAME_MAX = 64
RING_MIN, RING_MAX = 1000, 2_000_000
PERIODIC_MAX = 256
# (3.12.0) tx.burst_ms: the bus time a lone sender may keep inside the adapter (0: the
# window alone, as before 3.12.0)
BURST_MS_MAX, BURST_MS_DEFAULT = 50, 8
BITRATE_MIN, BITRATE_MAX = 5_000, 1_000_000
DATA_BITRATE_MAX = 15_000_000
# the bit timing a CAN controller takes at most (the largest of Linux's drivers: a segment
# of 256 time quanta, a jump width of 128), and a time quantum of 1 ms
SJW_MAX, SEG_MAX, TQ_MAX_NS = 128, 256, 1_000_000
# a Linux network interface name (IFNAMSIZ - 1 characters, no "/" or white space)
_IFNAME = re.compile(r"[^\s/:]{1,15}")


@dataclass
class CanMatch:
    """Which adapter, when the channel name alone is not stable (Linux numbers can0, can1 ...
    in the order the adapters appear): its USB serial number or its USB port path (1-2.3)."""
    serial: str = ""
    usb_path: str = ""


@dataclass
class PythonCanSettings:
    """The adapter as python-can opens it (Windows; any adapter python-can knows)."""
    interface: str = "kvaser"
    channel: str = "0"
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class CanAdapter:
    backend: str = "auto"   # auto | socketcan | pythoncan | sim
    channel: str = ""       # socketcan: the interface (can0); sim: the simulated bus's name
    match: CanMatch = field(default_factory=CanMatch)
    pythoncan: PythonCanSettings = field(default_factory=PythonCanSettings)


@dataclass
class CanBusSection(BusSettings):
    """The bit timing and the modes the adapter is set to (BusSettings), and whether
    ser2netweb sets them at all: with manage false it only reports what the adapter runs."""
    manage: bool = True


@dataclass
class PeriodicJob:
    """A frame the bus sends every `period_ms` while transmission is allowed (the UI's
    periodic list)."""
    id: str = ""
    can_id: str = ""        # "123", "18DAF110x"
    data: str = ""          # hex
    fd: bool = False
    brs: bool = False
    period_ms: float = 100.0
    enabled: bool = True
    note: str = ""


@dataclass
class CanTxPolicy:
    enabled: bool = field(default=False, metadata=_ONLY_TRUE)  # anything but JSON true is off
    allow_ids: str = ""             # "100-1FF, 7DF, 18DA0000x-18DAFFFFx"; "" = every identifier
    rate_limit: int = 0             # frames per second and session, 0 = none
    max_age_ms: int = 2000          # a frame not sent within this long is given up
    window: int = 4                 # frames inside the adapter at a time (1..8)
    # (3.12.0) while one session alone has frames waiting and no periodic frame runs: up
    # to this much bus time inside the adapter (at most 32 frames), 0..50, 0 = the window
    burst_ms: int = BURST_MS_DEFAULT
    stuck_ms: int = 300             # no echo for this long: the bus is reported stuck
    session_queue: int = 1000       # frames a session may have waiting
    max_load_percent: float = 0.0   # generated traffic waits above this bus load, 0 = never
    operators_may_configure: bool = False
    periodic: list[PeriodicJob] = field(default_factory=list)


@dataclass
class CanService:
    """A network service of the bus (socketcand, SLCAN over TCP, cannelloni, pcap)."""
    enabled: bool = field(default=False, metadata=_ONLY_TRUE)
    bind_ip: str = "127.0.0.1"
    port: int = 0
    allowed_client_ips: list[str] = field(default_factory=list)
    tx: bool = field(default=False, metadata=_ONLY_TRUE)  # clients may send
    max_clients: int = 8
    beacon: bool = False            # socketcand: announce the bus on UDP 42000
    udp: bool = True                # cannelloni: a UDP peer (`peer`) ...
    tcp: bool = False               # ... and/or a TCP server on `port`
    peer: str = ""                  # cannelloni UDP: the other end, "ip:port"


SERVICE_PORTS = {"socketcand": 29536, "slcan": 3333, "cannelloni": 20000, "pcap": 0}


def _service(port: int, **kw: Any) -> Any:
    return field(default_factory=lambda: CanService(port=port, **kw))


@dataclass
class CanServices:
    socketcand: CanService = _service(SERVICE_PORTS["socketcand"])
    slcan: CanService = _service(SERVICE_PORTS["slcan"])
    cannelloni: CanService = _service(SERVICE_PORTS["cannelloni"])
    pcap: CanService = _service(SERVICE_PORTS["pcap"])


# the formats a trace of a bus can be written in (formats.FORMATS: the writable ones)
RECORD_FORMATS = ("candump", "asc", "csv", "trc", "pcapng", "blf")
ROTATE_MB_MAX = 4096.0
ROTATE_MINUTES_MAX = 7 * 24 * 60.0
KEEP_DAYS_MAX = 3650.0
KEEP_MB_MAX = 1024.0 * 1024


LEND_PORT = 3240                  # the USB/IP port (usbipd's, the clients' default)
LEND_MINUTES_MAX = 24 * 60
REATTACH_MAX = 3600


@dataclass
class CanLend:
    """Exclusive mode: the bus's USB adapter lent to one developer PC at a time over USB/IP
    (ser2netweb/can/lend.py), so the vendor's own tools there use it as if it were plugged
    in. Linux, with the helper (ser2netweb/helper/usb.py); off by default. Buses that lend
    on the same address and port share one listener."""
    enabled: bool = field(default=False, metadata=_ONLY_TRUE)
    bind_ip: str = "127.0.0.1"
    port: int = LEND_PORT
    allowed_client_ips: list[str] = field(default_factory=list)  # [] = any address
    max_minutes: int = 240          # the longest lease
    # only a client that took a lease through ser2netweb (the REST API) may attach it; off:
    # any of allowed_client_ips may attach the adapter while nobody has it
    require_lease: bool = field(default=True, metadata=_PROTECTIVE)
    reattach_seconds: int = 60      # a lease outlives its client's going away this long


@dataclass
class CanRecord:
    ring_frames: int = 100_000      # the frames kept in memory (the trace view, the flight recorder)
    # the continuous trace of the bus: traces/can/<bus id>-trace-<UTC time>.<ext>, a new file
    # after rotate_mb (before compression) or rotate_minutes (0: by size only)
    trace: bool = field(default=False, metadata=_ONLY_TRUE)
    format: str = "candump"         # RECORD_FORMATS
    gzip: bool = False              # <name>.<ext>.gz (not BLF, which is compressed already)
    rotate_mb: float = 64.0
    rotate_minutes: float = 60.0
    # retention of every trace file of the bus (the continuous trace, captures, exports):
    # older than keep_days go (0: Settings' trace age, trace_max_age_days), and the oldest
    # go while all of them take more than keep_mb (0: no limit); hourly, and the continuous
    # trace also at each new file
    keep_days: float = 0.0
    keep_mb: float = 1024.0


@dataclass
class CanLocks:
    max_minutes: int = 240          # the longest a transmit or settings lock is held


# ---------------------------------------------------------------------------- signals
# The checksum methods a message's E2E rule may name (signals.CHECKSUMS has the functions)
CHECKSUM_METHODS = ("xor", "crc8_sae_j1850", "crc8_autosar", "sum")
DATABASES_MAX = 16          # database files attached to one bus
DB_NAME_MAX = 100
DB_EXTENSIONS = (".dbc", ".arxml", ".xml", ".kcd", ".sym")
START_VALUES_MAX = 4096
E2E_MAX = 1024
HISTORY_MAX = 10_000
# a database file's name: letters, digits, "._ -", not starting with a dot; no folders
_DB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,99}")
_WINDOWS_DEVICES = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                    *(f"lpt{i}" for i in range(1, 10))}


def valid_db_name(name: Any) -> bool:
    """Whether `name` can be the file name of a database of a bus (<data>/can/<id>/db/):
    no folder, not hidden, a database extension, no device name of Windows."""
    if not isinstance(name, str) or not _DB_NAME.fullmatch(name) or name.endswith((" ", ".")):
        return False
    stem, ext = (name.rsplit(".", 1) + [""])[:2]
    return ("." + ext.lower()) in DB_EXTENSIONS and stem.split(".")[0].lower() not in _WINDOWS_DEVICES


@dataclass
class E2eRule:
    """How a message's rolling counter and checksum are filled in when the server sends
    it (signals.py: an ad-hoc send, the rest-bus simulation)."""
    message: str = ""          # the message's name in the database
    counter: str = ""          # its rolling counter signal ("" = none)
    counter_step: int = 1
    counter_max: int = 0       # it wraps after this raw value (0: the signal's largest)
    checksum: str = ""         # its checksum signal ("" = none)
    method: str = "crc8_sae_j1850"   # CHECKSUM_METHODS (more: signals.register_checksum)
    data_id: int = -1          # 0..65535: put in front of the data, low byte first (AUTOSAR E2E)


@dataclass
class CanSignalsConfig:
    """The CAN databases of a bus and what the server does with them (signals.py,
    restbus.py). Nothing is decoded while no database is attached."""
    databases: list[str] = field(default_factory=list)   # file names in <data>/can/<id>/db/
    simulate: list[str] = field(default_factory=list)    # nodes the rest-bus simulation plays
    # "Message.Signal": the value it starts with (a number, or a value table's name);
    # else the database's GenSigStartValue, else 0
    start_values: dict[str, Any] = field(default_factory=dict)
    e2e: list[E2eRule] = field(default_factory=list)
    history: int = 300         # values kept per signal for plots
    sample_ms: int = 100       # ... at most one per this many ms (0: every frame)
    # the rest-bus simulation of `simulate` starts with the bus (as user "restbus") while
    # transmission is allowed
    autostart: bool = field(default=False, metadata=_ONLY_TRUE)


# ---------------------------------------------------------------------------- alerts
ALERT_KINDS = ("bus_off", "error_passive", "silent", "id_missing", "signal", "error_rate")
SIGNAL_OPS = ("above", "below", "outside", "inside", "change", "equal")
ALERT_RULES_MAX = 256


@dataclass
class AlertRule:
    """One alert of a bus (alerts.py): raised when its condition holds (for delay_s),
    cleared when it has been gone for clear_s; both are logged and notified."""
    id: str = ""
    name: str = ""             # what the notification calls it ("" = made from the rule)
    kind: str = "bus_off"      # ALERT_KINDS
    enabled: bool = True
    seconds: float = 10.0      # silent: quiet this long; error_rate: averaged over this
    can_id: str = ""           # id_missing: the identifier ("123", "18DAF110x")
    periods: float = 3.0       # id_missing: missing for this many periods
    period_ms: float = 0.0     # id_missing: its period (0: as measured)
    message: str = ""          # signal: the message ...
    signal: str = ""           # ... and its signal
    op: str = "above"          # signal: SIGNAL_OPS
    value: float = 0.0         # above / below / equal: the limit; change: the least change
    low: float = 0.0           # outside / inside
    high: float = 0.0
    hysteresis: float = 0.0    # a value must come back this far before the alert clears
    rate: float = 1.0          # error_rate: error frames per second
    delay_s: float = 0.0       # the condition must hold this long before it is raised
    clear_s: float = 0.0       # ... and be gone this long before it is cleared
    repeat_s: float = 60.0     # at most one notification of this rule per this long


@dataclass
class CanAlerts:
    enabled: bool = field(default=False, metadata=_ONLY_TRUE)
    rules: list[AlertRule] = field(default_factory=list)
    max_per_minute: int = 10   # notifications of this bus's alerts, beyond: counted, not sent


# ---------------------------------------------------------------------------- MQTT
MQTT_FRAMES = ("off", "json", "batch")
MQTT_PAYLOADS = ("plain", "sparkplug_b")
MQTT_VALUES = ("text", "json")


@dataclass
class CanMqtt:
    """The bus on an MQTT broker (mqtt.py): its frames, its decoded signals (plain topics
    or Sparkplug B metrics), its status, and a command topic that sends frames through the
    transmit policy. The connection settings are those of a mapping's MQTT."""
    enabled: bool = field(default=False, metadata=_ONLY_TRUE)
    host: str = ""
    port: int = 1883
    base_topic: str = ""       # e.g. "lab/can0"
    qos: int = 0
    tls: bool = field(default=False, metadata=_PROTECTIVE)
    username: str = ""
    password: str = ""
    client_id: str = ""
    ca_file: str = ""
    client_cert: str = ""
    client_key: str = ""
    client_key_password: str = ""
    tls_check_hostname: bool = field(default=True, metadata=_PROTECTIVE)
    protocol: str = "3.1.1"
    clean_start: bool = True
    session_expiry_s: int = 0
    message_expiry_s: int = 0
    frames: str = "off"        # MQTT_FRAMES: <base>/frames/<id> per frame, or <base>/frames batched
    frame_ids: str = ""        # which frames (tx.allow_ids' syntax; "" = all)
    batch_ms: int = 100
    signals: bool = True       # decoded signals: <base>/signals/<message>/<signal>
    value_format: str = "text"  # MQTT_VALUES
    retain: bool = False       # signal values retained (a subscriber gets the latest at once)
    signals_ms: int = 500      # a message's values at most once per this many ms
    #                            (0: the latest every 50 ms, mqtt.TICK_S)
    status: bool = True        # <base>/bus: the bus's state (retained)
    status_s: int = 10
    payload_format: str = "plain"   # MQTT_PAYLOADS: signals as Sparkplug B metrics
    sparkplug_group_id: str = "ser2netweb"
    sparkplug_node_id: str = ""     # "" = the bus's name
    sparkplug_primary_host_id: str = ""
    # <base>/send (and Sparkplug B DCMD) send frames, through the transmit policy
    commands: bool = field(default=False, metadata=_ONLY_TRUE)


@dataclass
class CanBusConfig:
    id: str = field(default_factory=_new_id)
    name: str = ""
    enabled: bool = True
    adapter: CanAdapter = field(default_factory=CanAdapter)
    bus: CanBusSection = field(default_factory=CanBusSection)
    tx: CanTxPolicy = field(default_factory=CanTxPolicy)
    services: CanServices = field(default_factory=CanServices)
    lend: CanLend = field(default_factory=CanLend)
    record: CanRecord = field(default_factory=CanRecord)
    locks: CanLocks = field(default_factory=CanLocks)
    signals: CanSignalsConfig = field(default_factory=CanSignalsConfig)
    alerts: CanAlerts = field(default_factory=CanAlerts)
    mqtt: CanMqtt = field(default_factory=CanMqtt)
    notes: str = ""
    # what reading the JSON object did (FieldNote); not saved
    input_notes: list[FieldNote] = field(default_factory=list, compare=False, repr=False)

    # ---------------------------------------------------------------- reading and writing
    @staticmethod
    def from_dict(d: dict[str, Any], notes: Optional[list[FieldNote]] = None,
                  path: str = "") -> CanBusConfig:
        notes = [] if notes is None else notes
        sub = ("adapter", "bus", "tx", "services", "lend", "record", "locks", "signals",
               "alerts", "mqtt")
        kw = _read_values(CanBusConfig, d, notes, path, skip=sub + ("id", "input_notes"))
        bus = CanBusConfig(**kw)
        bus.id = _mapping_id_from(d.get("id"))
        a = _section(d, "adapter", path)
        bus.adapter = CanAdapter(**_read_values(CanAdapter, a, notes, path + "adapter.",
                                                skip=("match", "pythoncan")))
        bus.adapter.match = CanMatch(**_read_values(
            CanMatch, _section(a, "match", path + "adapter."), notes, path + "adapter.match."))
        bus.adapter.pythoncan = PythonCanSettings(**_read_values(
            PythonCanSettings, _section(a, "pythoncan", path + "adapter."), notes,
            path + "adapter.pythoncan."))
        bus.bus = CanBusSection(**_read_values(CanBusSection, _section(d, "bus", path), notes,
                                               path + "bus."))
        t = _section(d, "tx", path)
        bus.tx = CanTxPolicy(**_read_values(CanTxPolicy, t, notes, path + "tx.",
                                            skip=("periodic", "allow_ids")))
        if "allow_ids" in t:
            bus.tx.allow_ids = _allow_ids(t["allow_ids"], notes, path + "tx.allow_ids")
        bus.tx.periodic = _periodic(t.get("periodic"), notes, path + "tx.periodic")
        _limit_burst(bus.tx, notes, path + "tx.")
        s = _section(d, "services", path)
        services = {}
        for name, port in SERVICE_PORTS.items():
            raw = _section(s, name, path + "services.")
            read = _read_values(CanService, raw, notes, f"{path}services.{name}.")
            read.setdefault("port", port)
            services[name] = CanService(**read)
        for key in s:
            if key not in SERVICE_PORTS:
                notes.append(FieldNote(f"{path}services.{key}", "unknown", s[key]))
        bus.services = CanServices(**services)
        bus.lend = CanLend(**_read_values(CanLend, _section(d, "lend", path), notes,
                                          path + "lend."))
        if isinstance(bus.lend.bind_ip, str):
            bus.lend.bind_ip = canonical_ip(bus.lend.bind_ip)
        bus.record = CanRecord(**_read_values(CanRecord, _section(d, "record", path), notes,
                                              path + "record."))
        bus.locks = CanLocks(**_read_values(CanLocks, _section(d, "locks", path), notes,
                                            path + "locks."))
        sg = _section(d, "signals", path)
        bus.signals = CanSignalsConfig(**_read_values(CanSignalsConfig, sg, notes,
                                                      path + "signals.", skip=("e2e",)))
        bus.signals.e2e = _objects(E2eRule, sg.get("e2e"), notes, path + "signals.e2e")
        al = _section(d, "alerts", path)
        bus.alerts = CanAlerts(**_read_values(CanAlerts, al, notes, path + "alerts.",
                                              skip=("rules",)))
        bus.alerts.rules = _objects(AlertRule, al.get("rules"), notes, path + "alerts.rules",
                                    with_id=True)
        mq = _section(d, "mqtt", path)
        bus.mqtt = CanMqtt(**_read_values(CanMqtt, mq, notes, path + "mqtt.",
                                          skip=("frame_ids",)))
        if "frame_ids" in mq:
            bus.mqtt.frame_ids = _allow_ids(mq["frame_ids"], notes, path + "mqtt.frame_ids")
        for svc in services.values():
            if isinstance(svc.bind_ip, str):
                svc.bind_ip = canonical_ip(svc.bind_ip)
        bus.input_notes = notes
        return bus

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("input_notes", None)
        return d

    def label(self) -> str:
        return self.name or self.id

    def listeners(self) -> list[tuple[str, str, int, str]]:
        """Where the bus's network services that are on listen: ("tcp" | "udp", bind IP,
        port, service name), for the checks against every other listener of ser2netweb
        (AppConfig._clashes). cannelloni listens on UDP and / or TCP; pcap on port 0 does
        not listen (the web API's GET .../pcap serves the same stream to a token)."""
        out = []
        for name in SERVICE_PORTS:
            svc: CanService = getattr(self.services, name)
            if svc.enabled is not True or not isinstance(svc.port, int) or svc.port <= 0:
                continue
            protos = ((["udp"] if svc.udp else []) + (["tcp"] if svc.tcp else [])
                      if name == "cannelloni" else ["tcp"])
            out += [(proto, svc.bind_ip, svc.port, name) for proto in protos]
        lend = self.lend
        if lend.enabled is True and isinstance(lend.port, int) and lend.port > 0:
            out.append(("tcp", lend.bind_ip, lend.port, "usbip"))
        return out

    # ---------------------------------------------------------------- checks
    def validate(self) -> None:
        """What a stored bus must be for it to be used at all; never stricter than what an
        older release of this code stored (it also runs when config.json is loaded)."""
        if not valid_mapping_id(self.id):
            raise ConfigError(_("Invalid CAN bus id: {0}.").format(_shown(self.id)))

    def validate_input(self) -> None:
        """An edit's checks (the UI, the REST API, an import): raises ConfigError, in the
        language of the request."""
        self.validate()
        if (spot := unstorable_text(self.to_dict())) is not None:
            raise ConfigError(_("{0} has a character that can't be stored: an unpaired "
                                "surrogate escape (\\ud800 to \\udfff).").format(spot))
        for note in self.input_notes:
            if note.kind in ("invalid", "switch_text"):
                raise ConfigError(note.error())
            if note.kind == "replaced" and note.path == "tx.burst_ms":
                # (read into its range, as config.json is: an edit is refused instead)
                raise ConfigError(_("tx.{0} must be between {1} and {2}.").format(
                    "burst_ms", 0, BURST_MS_MAX))
        name = self.name.strip() if isinstance(self.name, str) else ""
        if not name:
            raise ConfigError(_("A CAN bus needs a name."))
        if len(name) > NAME_MAX:
            raise ConfigError(_("A CAN bus name is at most {0} characters.").format(NAME_MAX))
        a = self.adapter
        if a.backend not in BACKENDS:
            raise ConfigError(_("The CAN backend must be one of {0}.").format(", ".join(BACKENDS)))
        kind = default_backend() if a.backend == "auto" else a.backend
        if kind in ("socketcan", "sim") and not (a.channel or a.match.serial
                                                 or a.match.usb_path):
            raise ConfigError(_("Choose the CAN adapter (its interface or its serial number)."))
        if kind == "socketcan" and a.channel and not _IFNAME.fullmatch(a.channel):
            raise ConfigError(_("Not a network interface name: {0}.").format(_shown(a.channel)))
        if kind == "pythoncan" and not a.pythoncan.interface.strip():
            raise ConfigError(_("Name the python-can interface (kvaser, pcan, ixxat …)."))
        b = self.bus
        timing = (b.sjw, b.data_sjw, b.tq, b.prop_seg, b.phase_seg1, b.phase_seg2, b.data_tq,
                  b.data_prop_seg, b.data_phase_seg1, b.data_phase_seg2)
        if any(value < 0 for value in timing):
            raise ConfigError(_("Bit timing values can't be negative (0: the adapter's choice)."))
        if (max(b.sjw, b.data_sjw) > SJW_MAX or max(b.tq, b.data_tq) > TQ_MAX_NS
                or max(b.prop_seg, b.phase_seg1, b.phase_seg2, b.data_prop_seg,
                       b.data_phase_seg1, b.data_phase_seg2) > SEG_MAX):
            raise ConfigError(_("A bit timing value is too large: the jump width is at most "
                                "{0}, a segment at most {1} time quanta, the time quantum at "
                                "most {2} ns.").format(SJW_MAX, SEG_MAX, TQ_MAX_NS))
        for tq, seg1, seg2 in ((b.tq, b.phase_seg1, b.phase_seg2),
                               (b.data_tq, b.data_phase_seg1, b.data_phase_seg2)):
            if tq and not (seg1 and seg2):
                raise ConfigError(_("A time quantum needs both phase segments too."))
        # (with a time quantum, the bit rate is what the segments give)
        bitrate = (segments_bitrate(b.tq, b.prop_seg, b.phase_seg1, b.phase_seg2) if b.tq
                   else b.bitrate)
        if not BITRATE_MIN <= bitrate <= BITRATE_MAX:
            if b.tq:
                raise ConfigError(_("The time quantum and the segments give {0} bit/s; the bit "
                                    "rate must be between {1} and {2} bit/s.").format(
                                        bitrate, BITRATE_MIN, BITRATE_MAX))
            raise ConfigError(_("The bit rate must be between {0} and {1} bit/s.").format(
                BITRATE_MIN, BITRATE_MAX))
        data_bitrate = (segments_bitrate(b.data_tq, b.data_prop_seg, b.data_phase_seg1,
                                         b.data_phase_seg2) if b.data_tq else b.data_bitrate)
        if b.fd and not bitrate <= data_bitrate <= DATA_BITRATE_MAX:
            if b.data_tq:
                raise ConfigError(_("The CAN FD time quantum and segments give {0} bit/s; the "
                                    "data bit rate must be between the bit rate and {1} "
                                    "bit/s.").format(data_bitrate, DATA_BITRATE_MAX))
            raise ConfigError(_("The CAN FD data bit rate must be between the bit rate and "
                                "{0} bit/s.").format(DATA_BITRATE_MAX))
        for sp in (b.sample_point, b.data_sample_point):
            if sp and not 0.5 <= sp <= 0.95:
                raise ConfigError(_("A sample point must be between 0.5 and 0.95 (or 0: the "
                                    "adapter's choice)."))
        if b.restart_ms < 0 or b.restart_ms > 60_000:
            raise ConfigError(_("The restart time after bus-off must be 0 to 60000 ms."))
        modes_problem(b)
        t = self.tx
        allow_ids_ranges(t.allow_ids)  # raises ConfigError
        if not 1 <= t.window <= 8:
            raise ConfigError(_("The transmit window must be 1 to 8 frames."))
        for value, low, high, what in ((t.rate_limit, 0, 100_000, "rate_limit"),
                                       (t.max_age_ms, 10, 600_000, "max_age_ms"),
                                       (t.stuck_ms, 50, 60_000, "stuck_ms"),
                                       (t.session_queue, 1, 100_000, "session_queue")):
            if not low <= value <= high:
                raise ConfigError(_("tx.{0} must be between {1} and {2}.").format(what, low, high))
        if not 0 <= t.max_load_percent <= 100:
            raise ConfigError(_("tx.max_load_percent must be between 0 and 100."))
        if len(t.periodic) > PERIODIC_MAX:
            raise ConfigError(_("At most {0} periodic frames.").format(PERIODIC_MAX))
        for job in t.periodic:
            job_problem(job, b.fd)
        for name in SERVICE_PORTS:
            svc: CanService = getattr(self.services, name)
            if not svc.enabled:
                continue
            if problem := bind_ip_problem(svc.bind_ip):
                raise ConfigError(problem)
            low = 0 if name == "pcap" else 1
            if not low <= svc.port <= 65535:
                raise ConfigError(_("TCP/UDP port must be between 1 and 65535."))
            _nets, ignored = client_networks(svc.allowed_client_ips)
            if ignored:
                raise ConfigError(_("Not an IP address or network: {0}.").format(
                    ", ".join(ignored)))
            if not 1 <= svc.max_clients <= 64:
                raise ConfigError(_("A service takes 1 to 64 clients."))
            if name == "cannelloni":
                if not (svc.udp or svc.tcp):
                    raise ConfigError(_("The cannelloni service needs UDP, TCP or both."))
                if svc.udp:
                    try:
                        udp_target(svc.peer)
                    except ValueError:
                        raise ConfigError(_("cannelloni over UDP needs the address of the "
                                            "other end (IP:port, [IPv6]:port).")) from None
        lend_problem(self.lend, kind)
        r = self.record
        if not RING_MIN <= r.ring_frames <= RING_MAX:
            raise ConfigError(_("record.ring_frames must be between {0} and {1}.").format(
                RING_MIN, RING_MAX))
        if r.format not in RECORD_FORMATS:
            raise ConfigError(_("The trace format must be one of {0}.").format(
                ", ".join(RECORD_FORMATS)))
        if r.format == "blf" and r.gzip:
            raise ConfigError(_("A BLF trace is compressed already: switch gzip off."))
        for amount, least, most, what in ((r.rotate_mb, 0.01, ROTATE_MB_MAX, "rotate_mb"),
                                          (r.rotate_minutes, 0.0, ROTATE_MINUTES_MAX,
                                           "rotate_minutes"),
                                          (r.keep_days, 0.0, KEEP_DAYS_MAX, "keep_days"),
                                          (r.keep_mb, 0.0, KEEP_MB_MAX, "keep_mb")):
            if not least <= amount <= most:
                raise ConfigError(_("record.{0} must be between {1} and {2}.").format(
                    what, f"{least:g}", f"{most:g}"))
        if not 1 <= self.locks.max_minutes <= 24 * 60:
            raise ConfigError(_("locks.max_minutes must be between 1 and 1440."))
        signals_problem(self.signals)
        alerts_problem(self.alerts)
        mqtt_problem(self.mqtt)

    def input_warnings(self) -> list[str]:
        """What an edit is told but not refused for (in the language of the request)."""
        unknown = [n.path for n in self.input_notes if n.kind == "unknown"]
        out = []
        if unknown:
            out.append(_("Not settings of this version, so they are ignored: {0}.").format(
                ", ".join(unknown[:20])))
        if self.tx.enabled and self.bus.listen_only:
            out.append(_("Transmission is on, but the adapter only listens: nothing can be "
                         "sent until it takes part in the bus."))
        if not self.bus.listen_only and not self.tx.enabled:
            out.append(_("The adapter takes part in the bus: it acknowledges every frame, "
                         "so a node that has no other partner sees its frames acknowledged."))
        if self.bus.loopback:
            out.append(_("Loopback is on: what the adapter sends comes back to it, and "
                         "nothing goes onto the bus (a test of the adapter alone)."))
        if self.lend.enabled is True:
            if not sys.platform.startswith("linux"):
                out.append(_("Lending the adapter over USB/IP needs a Linux computer; on "
                             "Windows share it by hand with usbipd-win."))
            elif _loopback(self.lend.bind_ip):
                out.append(_("Lending listens on a loopback address: a developer PC can "
                             "reach it only through an SSH tunnel. Set its address to "
                             "0.0.0.0 or to this computer's LAN address."))
        r = self.record
        if r.trace is True and r.format == "blf":
            if importlib.util.find_spec("can") is None:
                out.append(_("A BLF trace needs python-can, which is not installed: the "
                             "trace is written as a candump log instead."))
        if r.trace is True and r.keep_mb and r.keep_mb < 2 * r.rotate_mb:
            out.append(_("record.keep_mb holds fewer than two trace files: each new file "
                         "deletes the one before it."))
        return out


def _loopback(ip: Any) -> bool:
    try:
        return ipaddress.ip_address(str(ip)).is_loopback
    except ValueError:
        return False


def modes_problem(b: BusSettings) -> None:
    """Raises ConfigError for test modes and transmitter delay compensation (TDC) that
    don't go together. Whether the adapter has them is its own to say (it refuses what it
    can't do, with the reason, when the settings are applied)."""
    if b.fd_non_iso and not b.fd:
        raise ConfigError(_("CAN FD non-ISO is a CAN FD setting: switch CAN FD on."))
    if b.tdc_mode not in TDC_MODES:
        raise ConfigError(_("The TDC mode is auto, manual, off, or empty for the driver’s "
                            "choice."))
    for name in ("tdcv", "tdco", "tdcf"):
        if not 0 <= getattr(b, name) <= TDC_MAX:
            raise ConfigError(_("{0} must be 0 to {1}.").format(name, TDC_MAX))
    if not b.fd and (b.tdc_mode or b.tdcv or b.tdco or b.tdcf):
        raise ConfigError(_("Transmitter delay compensation (TDC) is a CAN FD setting: "
                            "switch CAN FD on."))
    if b.tdc_mode in ("", "off") and (b.tdcv or b.tdco or b.tdcf):
        raise ConfigError(_("TDC values (tdcv, tdco, tdcf) need the TDC mode auto or "
                            "manual."))
    if b.tdc_mode == "manual" and not (b.tdcv and b.tdco):
        raise ConfigError(_("Manual TDC needs tdcv (the delay) and tdco (the offset)."))
    if b.tdc_mode == "auto" and b.tdcv:
        raise ConfigError(_("Automatic TDC measures tdcv itself: leave it 0."))
    # (auto without tdco: the driver computes it; a filter window is set against a tdco)
    if b.tdcf and not b.tdco:
        raise ConfigError(_("The TDC filter window (tdcf) needs tdco as well."))


def lend_problem(lend: CanLend, kind: str) -> None:
    """Raises ConfigError for a `lend` section an edit can't store (`kind`: the backend)."""
    if lend.enabled is not True:
        return
    if kind == "sim":
        raise ConfigError(_("The simulated bus has no USB adapter to lend."))
    if problem := bind_ip_problem(lend.bind_ip):
        raise ConfigError(problem)
    if not 1 <= lend.port <= 65535:
        raise ConfigError(_("TCP/UDP port must be between 1 and 65535."))
    _nets, ignored = client_networks(lend.allowed_client_ips)
    if ignored:
        raise ConfigError(_("Not an IP address or network: {0}.").format(", ".join(ignored)))
    if not 1 <= lend.max_minutes <= LEND_MINUTES_MAX:
        raise ConfigError(_("lend.max_minutes must be between 1 and {0}.").format(
            LEND_MINUTES_MAX))
    if not 0 <= lend.reattach_seconds <= REATTACH_MAX:
        raise ConfigError(_("lend.reattach_seconds must be between 0 and {0}.").format(
            REATTACH_MAX))
    if not lend.require_lease and not lend.allowed_client_ips:
        raise ConfigError(_("Without a lease, name the client addresses that may attach the "
                            "adapter (lend.allowed_client_ips)."))


def _read_values(cls: Any, d: dict[str, Any], notes: list[FieldNote], path: str = "",
                 skip: tuple[str, ...] = ()) -> dict[str, Any]:
    """_read_fields(), and a fraction where a whole number belongs is cut to one with a note:
    loading config.json notes it, an edit (validate_input) refuses it. What is above 0 stays
    above it (0 often means "no limit" or "off")."""
    before = len(notes)
    out = _read_fields(cls, d, notes, path, skip=skip)
    hints = _hints(cls)
    for name, value in out.items():
        if hints[name] is int and isinstance(value, float):
            out[name] = used = int(value) or (1 if value > 0 else 0)
            notes[before:] = [n for n in notes[before:] if n.path != path + name]
            notes.append(FieldNote(path + name, "invalid", d[name], used, "int"))
    return out


def _allow_ids(value: Any, notes: list[FieldNote], path: str) -> str:
    """tx.allow_ids (and mqtt.frame_ids, which has the same syntax) from JSON. "" allows every
    identifier, so what is no text must not become that: a list (as allowed_client_ips is one) is read as its entries, anything else as a
    text that names no identifier, and the hub then allows none. An edit refuses both."""
    if value is None or isinstance(value, str):
        return value or ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        used, kind = str(value), "converted"
    else:
        used, kind = _shown(value, 200), "invalid"
        if isinstance(value, list):
            texts = [v if isinstance(v, str) else _shown(v) for v in value]
            if not value or any(v.strip(" ,;") for v in texts):
                used = ", ".join(texts)
    notes.append(FieldNote(path, kind, value, used, "str"))
    return used


def _limit_burst(tx: CanTxPolicy, notes: list[FieldNote], path: str) -> None:
    """(3.12.0) tx.burst_ms outside 0..BURST_MS_MAX takes the nearest value it can have,
    with a note: loading config.json notes it, an edit (validate_input) refuses it."""
    value = tx.burst_ms
    if 0 <= value <= BURST_MS_MAX:
        return
    used = min(max(value, 0), BURST_MS_MAX)
    notes.append(FieldNote(
        path + "burst_ms", "replaced", value, used,
        why=f"{path}burst_ms {value} is not 0..{BURST_MS_MAX} ms: {used} is used"))
    tx.burst_ms = used


def _periodic(raw: Any, notes: list[FieldNote], path: str) -> list[PeriodicJob]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        notes.append(FieldNote(path, "invalid", raw, [], "list"))
        return []
    out: list[PeriodicJob] = []
    ids = _EntryIds()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            notes.append(FieldNote(f"{path}[{i}]", "invalid", item, None, "object"))
            continue
        job = PeriodicJob(**_read_values(PeriodicJob, item, notes, f"{path}[{i}].",
                                         skip=("id",)))
        job.id = ids.of(item)
        out.append(job)
    return out


class _EntryIds:
    """The ids of the entries of one list (periodic frames, alert rules), in their order. Each
    entry costs the same, however many there are (the limit on their number is an edit's)."""

    def __init__(self) -> None:
        self._used: set[str] = set()
        self._alike: dict[str, int] = {}               # content -> entries with it so far
        self._last: dict[str, tuple[int, str]] = {}    # an id -> the last one derived from it

    def of(self, item: dict[str, Any]) -> str:
        """The id of an entry: its own when it has one (one that is no valid id: derived from
        it), else one derived from its content (and, among entries alike, their order): the
        same at every load of the same entries, also after edits of the others (a change of
        its own content gives it another). One id per entry of the list."""
        given = item.get("id")
        if given:
            wanted = _mapping_id_from(given)
        else:
            content = json.dumps({k: v for k, v in item.items() if k != "id"}, sort_keys=True,
                                 default=str)
            n = self._alike.get(content, 0)
            self._alike[content] = n + 1
            wanted = _mapping_id_from(f"{content} #{n}")
        k, entry_id = self._last.get(wanted, (0, wanted))
        while entry_id in self._used:
            k += 1
            entry_id = _mapping_id_from(f"{entry_id} #{k}")
        self._last[wanted] = k, entry_id
        self._used.add(entry_id)
        return entry_id


def _objects(cls: Any, raw: Any, notes: list[FieldNote], path: str, *,
             with_id: bool = False) -> list[Any]:
    """A JSON list of objects read as `cls` (an entry that is no object is left out, with
    a note); `with_id`: each gets an id (_EntryIds: the same at every load, one per entry),
    as the periodic list's."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        notes.append(FieldNote(path, "invalid", raw, [], "list"))
        return []
    out: list[Any] = []
    ids = _EntryIds()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            notes.append(FieldNote(f"{path}[{i}]", "invalid", item, None, "object"))
            continue
        obj = cls(**_read_values(cls, item, notes, f"{path}[{i}].",
                                 skip=("id",) if with_id else ()))
        if with_id:
            obj.id = ids.of(item)
        out.append(obj)
    return out


def _finite(*values: Any) -> bool:
    return all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in values)


def signals_problem(sg: CanSignalsConfig) -> None:
    """Raises ConfigError for a `signals` section an edit can't take. Whether the files,
    messages and signals it names exist is told by the bus's status, not refused here."""
    if len(sg.databases) > DATABASES_MAX:
        raise ConfigError(_("At most {0} databases per CAN bus.").format(DATABASES_MAX))
    for name in sg.databases:
        if not valid_db_name(name):
            raise ConfigError(_("Not a database file name: {0} (letters, digits, . _ - and "
                                "spaces; .dbc, .arxml, .kcd or .sym).").format(_shown(name)))
    if len(set(sg.databases)) != len(sg.databases):
        raise ConfigError(_("A database is attached twice."))
    if any(not isinstance(n, str) or not n.strip() for n in sg.simulate):
        raise ConfigError(_("Name the nodes the rest-bus simulation plays."))
    if len(sg.start_values) > START_VALUES_MAX:
        raise ConfigError(_("At most {0} start values.").format(START_VALUES_MAX))
    for key, value in sg.start_values.items():
        message, dot, signal = str(key).partition(".")
        if not (dot and message and signal):
            raise ConfigError(_("A start value is named Message.Signal: {0}.").format(
                _shown(key)))
        if not (isinstance(value, str) or _finite(value)):
            raise ConfigError(_("The start value of {0} must be a number or a value's "
                                "name.").format(_shown(key)))
    if len(sg.e2e) > E2E_MAX:
        raise ConfigError(_("At most {0} counter and checksum rules.").format(E2E_MAX))
    seen = set()
    for rule in sg.e2e:
        if not rule.message.strip() or not (rule.counter.strip() or rule.checksum.strip()):
            raise ConfigError(_("A counter and checksum rule names its message and its "
                                "counter or checksum signal."))
        if rule.message in seen:
            raise ConfigError(_("Message {0} has two counter and checksum rules.").format(
                _shown(rule.message)))
        seen.add(rule.message)
        if rule.checksum and rule.method not in CHECKSUM_METHODS:
            raise ConfigError(_("The checksum method must be one of {0}.").format(
                ", ".join(CHECKSUM_METHODS)))
        if not 1 <= rule.counter_step <= 255 or rule.counter_max < 0:
            raise ConfigError(_("A counter steps by 1 to 255 and wraps at 0 or more."))
        if not -1 <= rule.data_id <= 0xFFFF:
            raise ConfigError(_("A data id is 0 to 65535 (-1: none)."))
    if not 10 <= sg.history <= HISTORY_MAX:
        raise ConfigError(_("signals.history must be between {0} and {1}.").format(
            10, HISTORY_MAX))
    if not 0 <= sg.sample_ms <= 60_000:
        raise ConfigError(_("signals.sample_ms must be between {0} and {1}.").format(0, 60000))


def alerts_problem(al: CanAlerts) -> None:
    """Raises ConfigError for an `alerts` section an edit can't take."""
    if len(al.rules) > ALERT_RULES_MAX:
        raise ConfigError(_("At most {0} alerts per CAN bus.").format(ALERT_RULES_MAX))
    if not 1 <= al.max_per_minute <= 600:
        raise ConfigError(_("alerts.max_per_minute must be between {0} and {1}.").format(
            1, 600))
    for rule in al.rules:
        if rule.kind not in ALERT_KINDS:
            raise ConfigError(_("An alert's kind must be one of {0}.").format(
                ", ".join(ALERT_KINDS)))
        times = (rule.seconds, rule.periods, rule.period_ms, rule.delay_s, rule.clear_s,
                 rule.repeat_s, rule.rate, rule.hysteresis)
        if not _finite(*times, rule.value, rule.low, rule.high) or any(t < 0 for t in times):
            raise ConfigError(_("An alert's times, rates and hysteresis are numbers of 0 or "
                                "more."))
        if len(rule.name) > NAME_MAX:
            raise ConfigError(_("An alert's name is at most {0} characters.").format(NAME_MAX))
        if rule.kind in ("silent", "error_rate") and not 0.5 <= rule.seconds <= 86400:
            raise ConfigError(_("An alert's time must be between 0.5 s and one day."))
        if rule.kind == "error_rate" and rule.rate <= 0:
            raise ConfigError(_("An error rate alert needs a rate above 0."))
        if rule.kind == "id_missing":
            try:
                parse_id(rule.can_id)
            except ValueError:
                raise ConfigError(_("Not a CAN identifier: {0}.").format(
                    _shown(rule.can_id))) from None
            if rule.periods < 1:
                raise ConfigError(_("A missing identifier is missing for 1 period or more."))
        if rule.kind == "signal":
            if not rule.message.strip() or not rule.signal.strip():
                raise ConfigError(_("A signal alert names its message and its signal."))
            if rule.op not in SIGNAL_OPS:
                raise ConfigError(_("A signal alert's test must be one of {0}.").format(
                    ", ".join(SIGNAL_OPS)))
            if rule.op in ("outside", "inside") and rule.low > rule.high:
                raise ConfigError(_("A range's low end can't be above its high end."))


def mqtt_problem(mq: CanMqtt) -> None:
    """Raises ConfigError for an `mqtt` section an edit can't take (when it is on)."""
    if not mq.enabled:
        return
    if not mq.host.strip():
        raise ConfigError(_("MQTT is enabled but no broker host is set."))
    if not 1 <= mq.port <= 65535:
        raise ConfigError(_("MQTT port must be between 1 and 65535."))
    if mq.qos not in (0, 1, 2):
        raise ConfigError(_("MQTT QoS must be 0, 1 or 2."))
    if mq.protocol not in ("3.1.1", "5"):
        raise ConfigError(_("The MQTT version must be 3.1.1 or 5."))
    if mq.payload_format not in MQTT_PAYLOADS:
        raise ConfigError(_("MQTT payload format must be one of {0}.").format(
            ", ".join(MQTT_PAYLOADS)))
    sparkplug = mq.payload_format == "sparkplug_b"
    base = mq.base_topic.strip()
    if not base and not sparkplug:
        raise ConfigError(_("MQTT is enabled but no base topic is set."))
    if any(c in base for c in "+#\0"):
        raise ConfigError(_("The MQTT base topic can't have '+', '#' or a NUL character."))
    if sparkplug:
        for text in (mq.sparkplug_group_id, mq.sparkplug_node_id,
                     mq.sparkplug_primary_host_id):
            if any(c in text for c in "/+#"):
                raise ConfigError(_("Sparkplug ids must not contain '/', '+' or '#'."))
        if not mq.sparkplug_group_id.strip():
            raise ConfigError(_("Sparkplug B needs a group ID."))
    if mq.frames not in MQTT_FRAMES:
        raise ConfigError(_("mqtt.frames must be one of {0}.").format(", ".join(MQTT_FRAMES)))
    if mq.value_format not in MQTT_VALUES:
        raise ConfigError(_("mqtt.value_format must be one of {0}.").format(
            ", ".join(MQTT_VALUES)))
    allow_ids_ranges(mq.frame_ids)  # raises ConfigError
    for value, low, high, what in ((mq.batch_ms, 10, 60_000, "batch_ms"),
                                   (mq.signals_ms, 0, 3_600_000, "signals_ms"),
                                   (mq.status_s, 1, 86_400, "status_s"),
                                   (mq.session_expiry_s, 0, 0xFFFFFFFF, "session_expiry_s"),
                                   (mq.message_expiry_s, 0, 0xFFFFFFFF, "message_expiry_s")):
        if not low <= value <= high:
            raise ConfigError(_("mqtt.{0} must be between {1} and {2}.").format(what, low,
                                                                                high))


def job_problem(job: PeriodicJob, bus_fd: bool) -> None:
    """Raises ConfigError for a periodic frame that can't be sent."""
    try:
        parse_id(job.can_id)
    except ValueError:
        raise ConfigError(_("Not a CAN identifier: {0}.").format(_shown(job.can_id))) from None
    data = hex_bytes(job.data)
    if job.fd and not bus_fd:
        raise ConfigError(_("A CAN FD frame needs a bus with CAN FD on."))
    if job.brs and not job.fd:
        raise ConfigError(_("Bit rate switch is a CAN FD setting."))
    if len(data) not in (FD_LENGTHS if job.fd else range(9)):
        raise ConfigError(_("A frame carries 0 to 8 bytes (CAN FD: 0-8, 12, 16, 20, 24, 32, "
                            "48 or 64)."))
    if not 0.1 <= job.period_ms <= 3_600_000:
        raise ConfigError(_("The period must be between 0.1 ms and one hour."))


def hex_bytes(text: str) -> bytes:
    """The bytes a hex text spells ("01 02 0a", "01020A", "01:02"). Raises ConfigError."""
    t = "".join(c for c in str(text) if c not in " :-_.,")
    try:
        return bytes.fromhex(t)
    except ValueError:
        raise ConfigError(_("Not hex bytes: {0}.").format(_shown(text))) from None


def allow_ids_ranges(text: str) -> list[tuple[int, int]]:
    """The identifier ranges of tx.allow_ids, each (low, high) with CAN_EFF_FLAG on 29-bit
    ones; [] when it is empty (every identifier). Raises ConfigError."""
    out = []
    for part in str(text or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        low_text, sep, high_text = part.partition("-")
        try:
            low = parse_id(low_text)
            high = parse_id(high_text) if sep else low  # ("100-" is no range)
        except ValueError:
            raise ConfigError(_("Not an identifier or a range of them: {0}.").format(
                _shown(part))) from None
        if (low & CAN_EFF_FLAG) != (high & CAN_EFF_FLAG) or high < low:
            raise ConfigError(_("Not an identifier or a range of them: {0}.").format(
                _shown(part)))
        out.append((low, high))
    return out


def id_allowed(ranges: list[tuple[int, int]], can_id: int) -> bool:
    """Whether an identifier (with CAN_EFF_FLAG, without RTR/ERR) is in allow_ids."""
    if not ranges:
        return True
    key = can_id & (CAN_EFF_FLAG | 0x1FFFFFFF)
    return any(low <= key <= high for low, high in ranges)


def bus_settings(section: CanBusSection) -> BusSettings:
    """The adapter settings of a bus's `bus` section."""
    names = {f.name for f in dataclasses.fields(BusSettings)}
    return BusSettings(**{k: v for k, v in asdict(section).items() if k in names})


def segments_bitrate(tq: int, prop_seg: int, phase_seg1: int, phase_seg2: int) -> int:
    """The bit rate a time quantum (ns) and segments (in quanta) give; 0 without them."""
    if tq <= 0 or phase_seg2 <= 0:
        return 0
    return round(1e9 / (tq * (1 + prop_seg + phase_seg1 + phase_seg2)))
