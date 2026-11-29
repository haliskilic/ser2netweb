"""The settings of a CAN bus (config.json: can_buses), read and written the way the rest of
config.json is (ser2netweb.config): every key optional, a value of the wrong type read as
the setting's type where that needs no guess, else its default, with a note; keys this
release does not know are left out, with a note. Nothing read from config.json is refused:
CanBusConfig.validate_input() checks an edit (the UI, the REST API, an import) only."""
from __future__ import annotations

import dataclasses
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import ipaddress
import sys

from ..config import (_ONLY_TRUE, _PROTECTIVE, ConfigError, FieldNote, _mapping_id_from,
                      _new_id, _read_fields, _section, _shown, bind_ip_problem, canonical_ip,
                      client_networks, udp_target, unstorable_text, valid_mapping_id)
from ..i18n import _
from .backend import BusSettings, default_backend
from .frame import CAN_EFF_FLAG, FD_LENGTHS, parse_id

BACKENDS = ("auto", "socketcan", "pythoncan", "sim")
CAN_BUSES_MAX = 32
NAME_MAX = 64
RING_MIN, RING_MAX = 1000, 2_000_000
PERIODIC_MAX = 256
BITRATE_MIN, BITRATE_MAX = 5_000, 1_000_000
DATA_BITRATE_MAX = 15_000_000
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


@dataclass
class CanLocks:
    max_minutes: int = 240          # the longest a transmit or settings lock is held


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
    notes: str = ""
    # what reading the JSON object did (FieldNote); not saved
    input_notes: list[FieldNote] = field(default_factory=list, compare=False, repr=False)

    # ---------------------------------------------------------------- reading and writing
    @staticmethod
    def from_dict(d: dict[str, Any], notes: Optional[list[FieldNote]] = None,
                  path: str = "") -> CanBusConfig:
        notes = [] if notes is None else notes
        sub = ("adapter", "bus", "tx", "services", "lend", "record", "locks")
        kw = _read_fields(CanBusConfig, d, notes, path, skip=sub + ("id", "input_notes"))
        bus = CanBusConfig(**kw)
        bus.id = _mapping_id_from(d.get("id"))
        a = _section(d, "adapter", path)
        bus.adapter = CanAdapter(**_read_fields(CanAdapter, a, notes, path + "adapter.",
                                                skip=("match", "pythoncan")))
        bus.adapter.match = CanMatch(**_read_fields(
            CanMatch, _section(a, "match", path + "adapter."), notes, path + "adapter.match."))
        bus.adapter.pythoncan = PythonCanSettings(**_read_fields(
            PythonCanSettings, _section(a, "pythoncan", path + "adapter."), notes,
            path + "adapter.pythoncan."))
        bus.bus = CanBusSection(**_read_fields(CanBusSection, _section(d, "bus", path), notes,
                                               path + "bus."))
        t = _section(d, "tx", path)
        bus.tx = CanTxPolicy(**_read_fields(CanTxPolicy, t, notes, path + "tx.",
                                            skip=("periodic",)))
        bus.tx.periodic = _periodic(t.get("periodic"), notes, path + "tx.periodic")
        s = _section(d, "services", path)
        services = {}
        for name, port in SERVICE_PORTS.items():
            raw = _section(s, name, path + "services.")
            read = _read_fields(CanService, raw, notes, f"{path}services.{name}.")
            read.setdefault("port", port)
            services[name] = CanService(**read)
        for key in s:
            if key not in SERVICE_PORTS:
                notes.append(FieldNote(f"{path}services.{key}", "unknown", s[key]))
        bus.services = CanServices(**services)
        bus.lend = CanLend(**_read_fields(CanLend, _section(d, "lend", path), notes,
                                          path + "lend."))
        if isinstance(bus.lend.bind_ip, str):
            bus.lend.bind_ip = canonical_ip(bus.lend.bind_ip)
        bus.record = CanRecord(**_read_fields(CanRecord, _section(d, "record", path), notes,
                                              path + "record."))
        bus.locks = CanLocks(**_read_fields(CanLocks, _section(d, "locks", path), notes,
                                            path + "locks."))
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
        (AppConfig._clashes). cannelloni listens on UDP and / or TCP; pcap on port 0 is
        served over HTTP only."""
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
        for tq, seg1, seg2 in ((b.tq, b.phase_seg1, b.phase_seg2),
                               (b.data_tq, b.data_phase_seg1, b.data_phase_seg2)):
            if tq and not (seg1 and seg2):
                raise ConfigError(_("A time quantum needs both phase segments too."))
        if not BITRATE_MIN <= b.bitrate <= BITRATE_MAX and not b.tq:
            raise ConfigError(_("The bit rate must be between {0} and {1} bit/s.").format(
                BITRATE_MIN, BITRATE_MAX))
        if b.fd and not b.data_tq and not b.bitrate <= b.data_bitrate <= DATA_BITRATE_MAX:
            raise ConfigError(_("The CAN FD data bit rate must be between the bit rate and "
                                "{0} bit/s.").format(DATA_BITRATE_MAX))
        for sp in (b.sample_point, b.data_sample_point):
            if sp and not 0.5 <= sp <= 0.95:
                raise ConfigError(_("A sample point must be between 0.5 and 0.95 (or 0: the "
                                    "adapter's choice)."))
        if b.restart_ms < 0 or b.restart_ms > 60_000:
            raise ConfigError(_("The restart time after bus-off must be 0 to 60000 ms."))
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
        if not RING_MIN <= self.record.ring_frames <= RING_MAX:
            raise ConfigError(_("record.ring_frames must be between {0} and {1}.").format(
                RING_MIN, RING_MAX))
        if not 1 <= self.locks.max_minutes <= 24 * 60:
            raise ConfigError(_("locks.max_minutes must be between 1 and 1440."))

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
        if self.lend.enabled is True:
            if not sys.platform.startswith("linux"):
                out.append(_("Lending the adapter over USB/IP needs a Linux computer; on "
                             "Windows share it by hand with usbipd-win."))
            elif _loopback(self.lend.bind_ip):
                out.append(_("Lending listens on a loopback address: a developer PC can "
                             "reach it only through an SSH tunnel. Set its address to "
                             "0.0.0.0 or to this computer's LAN address."))
        return out


def _loopback(ip: Any) -> bool:
    try:
        return ipaddress.ip_address(str(ip)).is_loopback
    except ValueError:
        return False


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


def _periodic(raw: Any, notes: list[FieldNote], path: str) -> list[PeriodicJob]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        notes.append(FieldNote(path, "invalid", raw, [], "list"))
        return []
    out: list[PeriodicJob] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            notes.append(FieldNote(f"{path}[{i}]", "invalid", item, None, "object"))
            continue
        job = PeriodicJob(**_read_fields(PeriodicJob, item, notes, f"{path}[{i}].",
                                         skip=("id",)))
        # (derived from what is there, so the id is the same at every load; one id per job)
        job.id = _mapping_id_from(item.get("id"))
        if any(j.id == job.id for j in out):
            job.id = _mapping_id_from(f"{path}[{i}] {job.id}")
        out.append(job)
    return out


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
