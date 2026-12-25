"""The diagnosis assistant of a CAN bus: rules over what the hub knows (its status
snapshot, the statistics, the per-identifier table, the recent error frames, the transmit
scheduler's state and the adapter's link info) that say in plain words what is most likely
wrong and what to try, and the start-up health report of the computer's CAN side (driver,
kernel, modules, blacklists, USB adapters, the helper).

    observer = BusObserver()              # keeps a short history (call sample() ~1/s)
    findings = diagnose(hub, observer)    # [{code, severity, title, explanation,
                                          #   evidence, suggestions, data}], worst first
    report = health_report()              # {kernel, modules, blacklist, usb, ..., findings}

The texts are translated when diagnose() / health_report() run, in the language of the
request that runs them (English outside a request: the log). The rules themselves are in
analyse(), which takes plain data (DiagInput), so they can be checked without a bus.

Built for the bench of somebody writing a CAN driver: a DUT, this adapter, maybe an
analyzer. The adapter cannot generate error frames, so a fault is seen, not provoked."""
from __future__ import annotations

import glob
import os
import platform
import re
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field, fields, replace
from typing import Any, Callable, Optional

from .. import clockwatch
from ..i18n import _, ngettext
from .backend import BusSettings
from .errors import (CAN_ERR_ACK, CAN_ERR_CRTL, CAN_ERR_CRTL_RX_OVERFLOW, CAN_ERR_PROT,
                     CAN_ERR_PROT_BIT, CAN_ERR_PROT_BIT0, CAN_ERR_PROT_BIT1,
                     CAN_ERR_PROT_FORM, CAN_ERR_PROT_LOC_ACK, CAN_ERR_PROT_LOC_ACK_DEL,
                     CAN_ERR_PROT_LOC_RES0, CAN_ERR_PROT_LOC_RES1, CAN_ERR_PROT_STUFF)
from .frame import CAN_ERR_FLAG, F_BRS, F_FD, Frame, fmt_id, frame_bits

SEVERITIES = ("error", "warning", "info")
_RANK = {s: i for i, s in enumerate(SEVERITIES)}
ARPHRD_CAN = "280"            # a CAN interface's type in /sys/class/net/<name>
RECENT_FRAMES = 5000          # the ring's last frames diagnose() looks at for error frames

# Kvaser USB devices: product id -> (name, first Linux release whose kvaser_usb has it)
KVASER_VENDOR = "0bfd"
KVASER_PRODUCTS: dict[str, tuple[str, tuple[int, int]]] = {
    "0117": ("Kvaser Leaf v3", (6, 9)),
}
# Kvaser's linuxcan (CANlib for Linux) drivers: with them loaded CANlib owns the adapter
LINUXCAN_MODULES = ("mhydra", "leaf", "usbcanII", "kvcommon", "kvvirtualcan", "pcican",
                    "pcicanII", "pciefd", "mhydra_usb")
KERNEL_MODULES = ("can", "can_raw", "can_dev", "kvaser_usb")
# (in modprobe's order: a file hides the ones of the same name in the folders after it)
MODPROBE_DIRS = ("/etc/modprobe.d", "/run/modprobe.d", "/usr/local/lib/modprobe.d",
                 "/usr/lib/modprobe.d", "/lib/modprobe.d")


@dataclass
class Thresholds:
    load_warn: float = 70.0          # bus load % for a warning
    load_error: float = 90.0
    error_ratio: float = 0.01        # error frames per frame for "bus errors"
    min_errors: int = 5              # error frames before a ratio counts
    window_s: float = 60.0           # the history the trend rules look at
    bench_ids: int = 16              # at most this many identifiers: a bench, not a vehicle
    silent_min_count: int = 5        # frames an identifier must have had to be missed
    silent_max_period_ms: float = 10_000.0


def finding(code: str, severity: str, title: str, explanation: str,
            evidence: Optional[list[str]] = None, suggestions: Optional[list[str]] = None,
            **data: Any) -> dict[str, Any]:
    return {"code": code, "severity": severity, "title": title, "explanation": explanation,
            "evidence": list(evidence or []), "suggestions": list(suggestions or []),
            "data": data}


# ---------------------------------------------------------------------------- history
OVERRUN_COUNTERS = ("rx_over_errors", "rx_fifo_errors", "overruns")   # in the link's detail


@dataclass
class Sample:
    """What one snapshot of the hub says, for the rules that look at a trend."""
    t: float
    state: str = ""
    link_state: str = ""
    tec: Optional[int] = None
    rec: Optional[int] = None
    restarts: Optional[int] = None
    rx: int = 0
    tx: int = 0
    errors: int = 0
    dropped: int = 0
    bus_off: int = 0
    no_ack: int = 0
    expired: int = 0
    failed: int = 0
    stuck: bool = False
    driver_bus_offs: Optional[int] = None   # the driver's own count (Linux: can_device_stats)
    since: Optional[float] = None    # when the hub started
    acked: bool = False              # tx counts frames another node acknowledged
    fault_frames: int = 0            # error frames of the commonest class of bus errors
    state_frames: int = 0            # error frames about the controller (at most this many)
    overruns: Optional[int] = None   # the driver's receive overruns (since it has the adapter)
    lost: dict[int, int] = field(default_factory=dict)   # session id -> its rx_lost

    @property
    def faults(self) -> int:
        """The error frames that tell of a bus error (at least this many), not only of a
        change of the controller's state: "error active again" or "restarted", which a
        driver also sends when the interface starts, is no fault of the bus."""
        return max(self.fault_frames, self.errors - self.state_frames)

    @staticmethod
    def of(snap: dict[str, Any], t: float) -> Sample:
        link = snap.get("link") or {}
        totals = snap.get("totals") or {}
        classes = totals.get("error_classes") or {}
        tx = snap.get("tx") or {}
        settings = snap.get("settings") or {}
        run = settings.get("actual") or settings.get("wanted") or {}
        detail = link.get("detail") or {}
        overruns = [int(detail[k] or 0) for k in OVERRUN_COUNTERS if k in detail]
        return Sample(t, str(snap.get("state", "")), str(link.get("state", "")),
                      link.get("tec"), link.get("rec"), link.get("restarts"),
                      int(totals.get("rx") or 0), int(totals.get("tx") or 0),
                      int(totals.get("errors") or 0), int(totals.get("dropped") or 0),
                      int(classes.get("bus-off") or 0), int(classes.get("no-ack") or 0),
                      int(tx.get("expired") or 0), int(tx.get("failed") or 0),
                      bool(tx.get("stuck")), detail.get("bus_off"), snap.get("since"),
                      tx.get("confirms") is True and not run.get("loopback")
                      and not run.get("presume_ack"),
                      max(int(classes.get(k) or 0) for k in ("bus-error", "protocol", "no-ack")),
                      sum(int(classes.get(k) or 0) for k in ("controller", "restarted")),
                      sum(overruns) if overruns else None,
                      {int(x.get("id") or 0): int(x["rx_lost"])
                       for x in snap.get("sessions") or [] if x.get("rx_lost")})

    def went_back(self, new: Sample) -> bool:
        """Whether the counters of `new` are behind these: it comes from a hub that started
        afresh, or was read before this one."""
        return new.rx < self.rx or new.errors < self.errors or new.tx < self.tx


def _own(history: list[Sample]) -> int:
    """This adapter's frames that another node acknowledged, over these samples."""
    return sum(b.tx - a.tx for a, b in zip(history, history[1:], strict=False)
               if a.acked and b.acked and b.tx > a.tx)


def _new_overruns(history: list[Sample]) -> int:
    """The receive overruns the driver counted over these samples (its count runs since the
    adapter was plugged in, and starts at 0 again with the next one)."""
    counts = [s.overruns for s in history if s.overruns is not None]
    return sum(max(0, b - a) for a, b in zip(counts, counts[1:], strict=False))


RETURNS_S = 600.0        # how long an identifier's return is remembered
LOOK_GAP_S = 1.0         # a look() keeps its sample when the newest one is this old


class BusObserver:
    """A short history of one hub: counters over time, and the identifiers that went silent
    and came back. sample() about once a second from one place; look() at every diagnosis,
    from any thread. Times are of a clock that no step of the system clock changes."""

    def __init__(self, keep_s: float = 300.0, max_samples: int = 900) -> None:
        self.keep_s = keep_s
        self.samples: deque[Sample] = deque(maxlen=max_samples)
        self.silent_since: dict[int, float] = {}
        # can_id -> when it came back from a silence, in the last RETURNS_S
        self.returned: dict[int, deque[float]] = {}
        self._lock = threading.Lock()

    @property
    def returns(self) -> dict[int, int]:
        """can_id -> the silences it came back from lately."""
        with self._lock:
            return {can_id: len(times) for can_id, times in self.returned.items()}

    def sample(self, snap: dict[str, Any], ids: Optional[list[dict[str, Any]]] = None,
               now: Optional[float] = None) -> Sample:
        with self._lock:
            t = clockwatch.steady() if now is None else now
            s = Sample.of(snap, t)
            self._keep(s)
            for row in ids or []:
                can_id = int(row.get("can_id", 0))
                if (row.get("tx") or 0) >= row.get("count", 0):
                    continue   # (its own frames: they pause with this adapter, no node left)
                if row.get("timeout"):
                    self.silent_since.setdefault(can_id, t)
                elif can_id in self.silent_since:
                    del self.silent_since[can_id]
                    self.returned.setdefault(can_id, deque(maxlen=1000)).append(t)
            self._forget_returns(t)
            return s

    def look(self, snap: dict[str, Any], seconds: float, now: Optional[float] = None
             ) -> tuple[list[Sample], list[Sample], dict[int, int]]:
        """For one diagnosis: the samples of the last `seconds` with this snapshot as the
        newest, the ones before them (up to the first of those), and the returns. The
        snapshot is kept only when the newest sample is old enough: many pages that poll
        leave the history as long as it is."""
        with self._lock:
            t = clockwatch.steady() if now is None else now
            s = Sample.of(snap, t)
            newest = self.samples[-1] if self.samples else None
            if newest is None or t - newest.t >= LOOK_GAP_S:
                self._keep(s)
                samples = list(self.samples)
            else:
                samples = list(self.samples)
                if not newest.went_back(s):
                    samples.append(s)
            self._forget_returns(t)
            history = [x for x in samples if t - x.t <= seconds]
            earlier = [x for x in samples if history and x.t <= history[0].t]
            return history, earlier, {i: len(times) for i, times in self.returned.items()}

    def _keep(self, s: Sample) -> None:
        if self.samples and self.samples[-1].went_back(s):
            if s.since is not None and s.since == self.samples[-1].since:
                return               # read before the newest one, by another thread
            self.samples.clear()     # the hub started afresh: counters from 0
        self.samples.append(s)
        while self.samples and s.t - self.samples[0].t > self.keep_s:
            self.samples.popleft()

    def _forget_returns(self, t: float) -> None:
        for can_id, times in list(self.returned.items()):
            while times and t - times[0] > RETURNS_S:
                times.popleft()
            if not times:
                del self.returned[can_id]

    def window(self, seconds: float, now: Optional[float] = None) -> list[Sample]:
        t = clockwatch.steady() if now is None else now
        with self._lock:
            return [s for s in self.samples if t - s.t <= seconds]


# ---------------------------------------------------------------------------- inputs
@dataclass
class DiagInput:
    snapshot: dict[str, Any]
    ids: list[dict[str, Any]] = field(default_factory=list)
    errors: list[Frame] = field(default_factory=list)       # recent error frames
    history: list[Sample] = field(default_factory=list)     # oldest first
    returns: dict[int, int] = field(default_factory=dict)   # BusObserver.returns
    health: Optional[dict[str, Any]] = None
    now: float = 0.0                 # time.time()
    limits: Thresholds = field(default_factory=Thresholds)
    # the minutes before the window (up to the window's first sample), oldest first
    earlier: list[Sample] = field(default_factory=list)
    steady: Optional[float] = None   # now on the samples' clock (None: the same as `now`)
    down: str = ""                   # the bus's network interface, when it is there but down


def diagnose(hub: Any, observer: Optional[BusObserver] = None, *,
             health: Optional[dict[str, Any]] = None, limits: Optional[Thresholds] = None,
             sysfs: str = "/sys") -> list[dict[str, Any]]:
    """The findings about a running hub, worst first (see analyse()). Cheap enough to
    call on every status poll; with an observer the trend rules see the last minutes."""
    snap = hub.snapshot()
    ids = hub.ids()
    ring = snap.get("ring") or {}
    last = int(ring.get("last_seq") or 0)
    recent = hub.recent(max(0, last - RECENT_FRAMES), RECENT_FRAMES) if last else []
    now, steady = time.time(), clockwatch.steady()
    lim = limits or Thresholds()
    # (a quiet bus's last frames may be hours old, those before a step of the clock back are
    # ahead of it)
    oldest, newest = (now - lim.window_s) * 1e9, (now + 5) * 1e9
    errors = [f for f in recent if f.can_id & CAN_ERR_FLAG and oldest <= f.ts <= newest]
    history: list[Sample] = []
    earlier: list[Sample] = []
    returns: dict[int, int] = {}
    if observer is not None:
        history, earlier, returns = observer.look(snap, lim.window_s, steady)
    return analyse(DiagInput(snap, ids, errors, history, returns, health, now, lim, earlier,
                             steady, _down_interface(snap, sysfs)))


def _down_interface(snap: dict[str, Any], sysfs: str = "/sys") -> str:
    """The CAN network interface that a bus without its adapter was told about, when it is
    there and only down ("": it is not, or this is no SocketCAN adapter)."""
    if snap.get("state") != "adapter-missing":
        return ""
    name = str((snap.get("adapter") or {}).get("name") or "")
    # (the error names it: a bus bound to a serial number may be about another adapter now)
    if not name or "/" in name or name not in str(snap.get("error") or "").replace(
            ".", " ").split():
        return ""
    folder = os.path.join(sysfs, "class", "net", name)
    try:
        flags = int(_read(os.path.join(folder, "flags")), 16)
    except ValueError:
        return ""
    return name if _read(os.path.join(folder, "type")) == ARPHRD_CAN and not flags & 1 else ""


# ---------------------------------------------------------------------------- the rules
OWN_NOW_S = 3.0


class _Facts:
    """What the rules read, worked out once."""

    def __init__(self, inp: DiagInput) -> None:
        snap = inp.snapshot
        self.inp = inp
        self.snap = snap
        self.state = str(snap.get("state", ""))
        self.link = snap.get("link") or {}
        self.detail = self.link.get("detail") or {}
        self.lstate = str(self.link.get("state") or "unknown")
        self.tec = self.link.get("tec")
        self.rec = self.link.get("rec")
        st = snap.get("settings") or {}
        self.settings = st
        self.actual = st.get("actual") or {}
        self.wanted = st.get("wanted") or {}
        run = self.actual or self.wanted
        self.listen_only = bool(run.get("listen_only"))
        self.fd = bool(run.get("fd"))
        self.berr = bool(run.get("berr_reporting", True))
        self.restart_ms = run.get("restart_ms")
        self.bitrate = run.get("bitrate")
        self.rates = snap.get("rates") or {}
        self.totals = snap.get("totals") or {}
        self.classes = self.totals.get("error_classes") or {}
        self.tx = snap.get("tx") or {}
        self.caps = set((snap.get("adapter") or {}).get("caps") or [])
        self.name = (snap.get("adapter") or {}).get("name") or self.link.get("name") or ""
        h = inp.history
        self.span = (h[-1].t - h[0].t) if len(h) >= 2 else 0.0

        def delta(attr: str, total: int) -> int:
            return (getattr(h[-1], attr) - getattr(h[0], attr)) if len(h) >= 2 else total

        self.rx = delta("rx", int(self.totals.get("rx") or 0))
        latest = h[-1] if h else Sample.of(snap, 0.0)
        # this adapter's frames that another node acknowledged: valid frames like received
        # ones; `own_now`: in the last seconds
        self.own = _own(h) if len(h) >= 2 else (latest.tx if latest.acked else 0)
        self.own_now = _own([x for x in h if h[-1].t - x.t <= OWN_NOW_S])
        self.valid = self.rx + self.own
        # the error frames that tell of a bus error; all of them while the adapter's state
        # says that there are some (with bus error reporting off only the state is told)
        self.error_frames = delta("errors", int(self.totals.get("errors") or 0))
        self.errors = delta("faults", latest.faults)
        if self.lstate in ("error-warning", "error-passive"):
            self.errors = max(self.errors, self.error_frames)
        self.overruns = _new_overruns(h)
        self.dropped = delta("dropped", int(self.totals.get("dropped") or 0))
        self.bus_offs = delta("bus_off", int(self.classes.get("bus-off") or 0))
        self.no_acks = delta("no_ack", int(self.classes.get("no-ack") or 0))
        self.expired = delta("expired", int(self.tx.get("expired") or 0))
        # bus-offs: the driver's bus-off count where it has one. Its restart count is no
        # measure: kvaser_usb counts every start of the interface as a restart, so a bus
        # set up anew (a scan, a flush by down and up) would look like a bus-off loop.
        if len(h) >= 2 and h[0].driver_bus_offs is not None \
                and h[-1].driver_bus_offs is not None:
            self.restarts = h[-1].driver_bus_offs - h[0].driver_bus_offs
        elif len(h) >= 2 and h[0].restarts is not None and h[-1].restarts is not None:
            self.restarts = h[-1].restarts - h[0].restarts
        else:
            self.restarts = self.bus_offs
        self.rec_rise = (h[-1].rec - h[0].rec) if len(h) >= 2 and h[0].rec is not None \
            and h[-1].rec is not None else 0
        # what the recent error frames say (drivers that fill in the details)
        self.ack_errors = self.bit_errors = self.form_errors = 0
        self.rx_overflow = self.fdf_errors = 0
        for f in inp.errors:
            can_id, data = f.can_id, f.data
            if can_id & CAN_ERR_ACK or (can_id & CAN_ERR_PROT and len(data) > 3 and data[3] in (
                    CAN_ERR_PROT_LOC_ACK, CAN_ERR_PROT_LOC_ACK_DEL)):
                self.ack_errors += 1
            elif can_id & CAN_ERR_PROT and len(data) > 3:
                if data[2] & (CAN_ERR_PROT_BIT | CAN_ERR_PROT_BIT0 | CAN_ERR_PROT_BIT1):
                    self.bit_errors += 1
                if data[2] & (CAN_ERR_PROT_FORM | CAN_ERR_PROT_STUFF):
                    self.form_errors += 1
                if data[2] & CAN_ERR_PROT_FORM and data[3] in (CAN_ERR_PROT_LOC_RES0,
                                                               CAN_ERR_PROT_LOC_RES1):
                    self.fdf_errors += 1   # where a CAN FD frame has its FDF bit
            if can_id & CAN_ERR_CRTL and len(data) > 1 and data[1] & CAN_ERR_CRTL_RX_OVERFLOW:
                self.rx_overflow += 1
        self.ack_seen = self.ack_errors > 0 or self.no_acks > 0

    def period(self) -> str:
        if self.span >= 1:
            return ngettext("in the last {0} second", "in the last {0} seconds",
                            round(self.span)).format(round(self.span))
        return _("since the bus started")


def _short(s: dict[str, Any]) -> str:
    if not s:
        return "?"
    text = f"{s.get('bitrate')} bit/s"
    if s.get("sample_point"):
        text += f" @ {100 * float(s['sample_point']):.1f} %"
    if s.get("fd"):
        text += f", CAN FD {s.get('data_bitrate')} bit/s"
    if s.get("listen_only"):
        text += ", " + _("listen only")
    return text


def _no_valid(f: _Facts) -> str:
    return ngettext("{0} error frame and no valid frame {1}.",
                    "{0} error frames and no valid frame {1}.", f.errors).format(
        f.errors, f.period())


def _wiring() -> str:
    return _("Check the wiring: CAN-H to CAN-H, CAN-L to CAN-L, a common ground, and "
             "120 Ω at each of the two ends (about 60 Ω between CAN-H and CAN-L with the "
             "power off).")


def _scan_hint() -> str:
    return _("Run the bit-rate scan (listen only) to find the bit rate the other nodes use.")


def analyse(inp: DiagInput) -> list[dict[str, Any]]:
    """The findings the data supports, worst first."""
    f = _Facts(inp)
    out: list[dict[str, Any]] = []
    health = list((inp.health or {}).get("findings") or [])
    if inp.down:
        out.append(_interface_down(f, inp.down))
        return _sorted(out + health)
    if f.state == "lent":
        out.append(_lent(f))
        return _sorted(out + health)
    if f.state in ("adapter-missing", "error"):
        out.append(_adapter_missing(f, health))
        return _sorted(out + health)
    if f.state in ("stopped", "starting"):
        out.append(finding("not-running", "info", _("The bus is not running"),
                           _("Nothing can be diagnosed while the bus is stopped.")
                           if f.state == "stopped" else
                           _("The adapter is being opened; ask again in a moment.")))
        return _sorted(out + health)
    if not f.link.get("up", True) and f.name and f.lstate != "bus-off":
        out.append(_interface_down(f, f.name))
        return _sorted(out + health)
    done: set[str] = set()
    for rule in (_bus_off, _no_ack, _no_valid_frames, _repeats_unacked, _bitrate_mismatch,
                 _fd_destroyed,
                 _tx_stuck, _bus_errors, _error_passive, _classic_on_fd, _rx_loss_adapter,
                 _rx_loss_host, _rx_loss_client, _tx_expired, _bus_load, _ids_silent,
                 _node_vanishes, _settings_differ, _berr_off, _test_modes, _earlier_trouble,
                 _acks_every_frame):
        item = rule(f, done)
        if item is not None:
            out.append(item)
            done.add(item["code"])
    # the bus runs, so what the computer lacks for some adapter does not stop this one: told
    # at the end, for information
    return _sorted(out) + [{**x, "severity": "info"} for x in health]


def _sorted(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda x: _RANK.get(x.get("severity", "info"), 9))


def _adapter_missing(f: _Facts, health: list[dict[str, Any]]) -> dict[str, Any]:
    evidence = [f.snap.get("error") or ""] if f.snap.get("error") else []
    if f.state == "error":      # (it may well be there: a wrong name, a driver's refusal)
        return finding("adapter-missing", "error", _("The adapter could not be opened"),
                       _("The bus's adapter can't be opened, so nothing is received or sent."),
                       evidence,
                       [_("Check the adapter settings of this bus: the backend, the channel or "
                          "interface name, the serial number."),
                        _("See the health report's findings below: the computer's CAN side "
                          "has problems.") if health else
                        _("Run the health report: it checks the driver, the kernel and the "
                          "USB adapters.")])
    tips = [_("Plug the adapter in (ser2netweb looks for it again every 2 seconds)."),
            _("Bind the bus to the adapter's serial number, so a renumbered interface (can1 "
              "instead of can0) is found again.")]
    if health:
        tips.append(_("See the health report's findings below: the computer's CAN side "
                      "has problems."))
    else:
        tips.append(_("Run the health report: it checks the driver, the kernel and the "
                      "USB adapters."))
    return finding("adapter-missing", "error", _("The adapter is not there"),
                   _("The bus's adapter can't be opened, so nothing is received or sent."),
                   evidence, tips)


def _lent(f: _Facts) -> dict[str, Any]:
    lease = (f.snap.get("lend") or {}).get("lease") or {}
    return finding("adapter-lent", "info", _("The adapter is lent out"),
                   _("The bus's adapter is lent to another computer over USB/IP, so nothing is "
                     "received or sent here. The bus goes on by itself once the lease ends."),
                   [_("Lent to {0} ({1}) until {2}.").format(
                       lease.get("user") or "?", lease.get("client") or "?",
                       lease.get("until_text") or "?")] if lease else [])


def _interface_down(f: _Facts, name: str) -> dict[str, Any]:
    tips = []
    if f.settings.get("manage"):
        tips.append(_("Let ser2netweb set the interface up: that needs the ser2netweb "
                      "helper (or ser2netweb running with CAP_NET_ADMIN)."))
    tips.append(_("Or set it up by hand: ip link set {0} up type can bitrate {1}").format(
        name, f.bitrate or 500000))
    return finding("interface-down", "warning", _("The interface is down"),
                   _("The interface {0} is down: nothing is received or sent.").format(name),
                   [str(f.settings["warning"])] if f.settings.get("warning") else [], tips)


def _bus_off(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    loop = f.restarts >= 2 or f.bus_offs >= 2
    if not loop and f.lstate != "bus-off":
        return None
    evidence = []
    if loop:
        evidence.append(ngettext("{0} bus-off {1}", "{0} bus-offs {1}",
                                 max(f.restarts, f.bus_offs)).format(
            max(f.restarts, f.bus_offs), f.period()))
    if f.tec is not None:
        evidence.append(_("Transmit error counter {0}, receive error counter {1}.").format(
            f.tec, f.rec if f.rec is not None else "?"))
    if f.rx == 0:
        evidence.append(_("No valid frame came from another node meanwhile."))
    tips = [_("Make sure every node runs the same bit rate and a similar sample point; "
              "a node that sends at another bit rate goes bus-off over and over."),
            _scan_hint(), _wiring(),
            _("On a CAN FD bus: a node without CAN FD (or with the other ISO / non-ISO "
              "mode) destroys every CAN FD frame.")]
    if f.restart_ms == 0 and f.lstate == "bus-off":
        evidence.append(_("restart_ms is 0: the adapter stays bus-off until it is "
                          "restarted by hand."))
        tips.insert(0, _("Restart the bus by hand (Restart after bus-off) once the cause is fixed."))
    elif loop:
        tips.append(_("While debugging, set restart_ms to 0: the adapter then stays "
                      "bus-off after the first time, and the frames before it show why."))
    if loop:
        return finding("bus-off-loop", "error", _("The adapter goes bus-off again and again"),
                       _("Its frames keep being destroyed: the transmit error counter passes "
                         "255 (bus-off), the adapter restarts after restart_ms and fails "
                         "again."), evidence, tips, restarts=max(f.restarts, f.bus_offs))
    return finding("bus-off", "error", _("The adapter is bus-off"),
                   _("Its transmit error counter passed 255 because its frames were "
                     "destroyed; a bus-off node neither sends nor acknowledges."),
                   evidence, tips)


def _no_ack(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    stuck = bool(f.tx.get("stuck"))
    passive_tx = f.lstate == "error-passive" and (f.tec or 0) >= 128 and (f.rec or 0) < 128
    if f.own_now > 0:    # (its frames are acknowledged: one that waits a moment is no proof)
        return None
    if not ((stuck and (f.ack_seen or passive_tx or f.rx == 0)) or (f.ack_seen and passive_tx)):
        return None
    if "bus-off" in done or "bus-off-loop" in done:
        return None
    evidence = []
    if stuck:
        since = f.tx.get("stuck_since")
        frame = f.tx.get("stuck_frame") or {}
        if since:
            evidence.append(_("The frame {0} has waited for an acknowledgement for {1:.1f} s; "
                              "everything after it waits too.").format(
                frame.get("id", "?"), max(0.0, (f.inp.now or time.time()) - float(since))))
    if f.tec is not None:
        evidence.append(_("Transmit error counter {0} ({1}).").format(f.tec, f.lstate))
    if f.no_acks or f.ack_errors:
        evidence.append(ngettext("{0} acknowledgement error", "{0} acknowledgement errors",
                                 max(f.no_acks, f.ack_errors)).format(
            max(f.no_acks, f.ack_errors)))
    if f.rx == 0:
        since = f.tx.get("stuck_since") or 0
        longer = bool(since) and (f.inp.now or time.time()) - float(since) > f.span + 1
        evidence.append((_("No frame came from another node {0} (the diagnosis looks back no "
                           "further).") if longer else
                         _("No frame came from another node {0}.")).format(f.period()))
    return finding(
        "no-ack", "error", _("Nobody acknowledges this adapter's frames"),
        _("A CAN frame counts as sent only when at least one other node acknowledges it. "
          "Nobody does here, so the adapter repeats the frame over and over; with "
          "acknowledgement errors only, its transmit error counter stops at 128 (error "
          "passive), so it never goes bus-off and repeats forever."), evidence,
        [_("Connect and power the other node. It must take part in the bus: not in "
           "listen-only (silent) mode, not in its configuration or initialisation mode, its "
           "CAN peripheral started."),
         _("Make sure both run the same bit rate."), _wiring(),
         _("Check the transceiver: powered, its standby or silent pin set to normal mode."),
         _("Once the cause is fixed, flush the waiting frame (Flush) if it should not go "
           "out any more.")],
        stuck_frame=f.tx.get("stuck_frame"), tec=f.tec)


def _no_valid_frames(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if not f.listen_only or f.rx > 0 or f.errors < 1:
        return None
    evidence = [_no_valid(f)]
    if f.ack_errors:
        evidence.append(_("The error frames report missing acknowledgements."))
    if f.bit_errors or f.form_errors:
        evidence.append(_("The error frames report bit, stuff or form errors."))
    explanation = _("This adapter only listens, so it never acknowledges. A node that is "
                    "alone on the bus apart from it gets no acknowledgement and repeats its "
                    "frame with error frames; a bit rate that differs from the sender's "
                    "looks the same.")
    return finding(
        "no-valid-frames", "error", _("Error frames but not one valid frame"), explanation,
        evidence,
        [_scan_hint(),
         _("Take part in the bus for a moment: if the frames come through then, the "
           "sending node has no other partner that acknowledges (it works only with the "
           "analyzer attached)."), _wiring()])


REPEAT_MAX_FRAMES = 2.0  # a frame that comes within this many times its own length repeats
REPEAT_MIN_COUNT = 200


def _frame_ms(f: _Facts, row: dict[str, Any]) -> float:
    """How long a frame of this identifier takes on the bus (0: the bit rate is unknown)."""
    if not f.bitrate:
        return 0.0
    flags = (F_FD if row.get("fd") else 0) | (F_BRS if row.get("brs") else 0)
    length = row.get("len")
    if length is None:
        length = len(row.get("data") or "") // 2
    nominal, data = frame_bits(int(row.get("can_id") or 0), flags, int(length))
    run = f.actual or f.wanted
    return 1000.0 * (nominal / f.bitrate + data / (run.get("data_bitrate") or f.bitrate))


def _repeats_unacked(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    """A listening adapter sees one node's frame back to back: nobody acknowledges it, and
    the node, error passive, repeats it with error flags that disturb no receiver. A frame
    of another node meanwhile tells that this one would acknowledge."""
    if not f.listen_only:
        return None
    rows = [r for r in f.inp.ids if (r.get("tx") or 0) < r.get("count", 0)
            and (r.get("age_ms") or 0) < 1000]
    if len(rows) != 1 or rows[0].get("count", 0) < REPEAT_MIN_COUNT or \
            not rows[0].get("period_avg_ms") or \
            rows[0]["period_avg_ms"] > REPEAT_MAX_FRAMES * _frame_ms(f, rows[0]):
        return None
    evidence = [_("{0}: every {1:.2f} ms ({2:.0f} per second), data {3}.").format(
        r.get("id"), r["period_avg_ms"], 1000.0 / r["period_avg_ms"], r.get("data") or "-")
        for r in rows]
    return finding(
        "repeats-unacked", "warning", _("One frame repeats back to back: nobody "
                                        "acknowledges it"),
        _("This adapter only listens, so it never acknowledges. The node that sends this "
          "frame has no other partner on the bus: it gets no acknowledgement and sends the "
          "frame again at once, over and over. Error passive, its error flags disturb no "
          "receiver, so every copy is seen here."), evidence,
        [_("Take part in the bus for a moment: if the repeats stop, the node only needed "
           "somebody to acknowledge."),
         _("Connect the node it talks to, or another node that takes part in the bus.")],
        ids=[r.get("id") for r in rows])


def _bitrate_mismatch(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if f.listen_only or f.valid > 0 or f.errors < 1:
        return None
    rising = f.rec_rise >= 8 or (f.rec or 0) >= 96 or float(f.rates.get("err_fps") or 0) >= 1
    if not rising and f.errors < 10:
        return None
    if "no-ack" in done and not (f.bit_errors or f.form_errors or (f.rec or 0) >= 96):
        return None
    evidence = [_no_valid(f)]
    if f.rec is not None:
        evidence.append((_("Receive error counter {0}, and rising.") if f.rec_rise > 0 else
                         _("Receive error counter {0}.")).format(f.rec))
    if f.bit_errors or f.form_errors:
        evidence.append(_("The error frames report bit, stuff or form errors."))
    return finding(
        "bitrate-mismatch", "error", _("The nodes most likely run different bit rates"),
        _("Every frame on the bus ends in an error and none comes through. Receivers' error "
          "counters climb to 128 (error passive) and stay there; a node that keeps sending "
          "at the other bit rate goes bus-off."), evidence,
        [_("Compare the bit rate of every node with this bus's {0} bit/s.").format(
            f.bitrate or "?"),
         _scan_hint(),
         _("Check the clock the firmware assumes: the crystal, the PLL, the peripheral "
           "clock's prescaler (an 8 MHz crystal taken for 16 MHz halves the bit rate)."),
         _("Work the timing registers out with the bit-timing calculator for the "
           "controller's real clock."),
         _("CAN FD: the data bit rate, the bit rate switch and the ISO / non-ISO mode must "
           "match too.")])


def _fd_destroyed(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if not f.fd:
        return None
    stuck_fd = bool(f.tx.get("stuck") and (f.tx.get("stuck_frame") or {}).get("fd"))
    jobs = f.snap.get("periodic") or []
    fd_failing = [j for j in jobs if j.get("fd") and (j.get("failed") or 0) > 0
                  and not j.get("sent")]
    classic_ok = any(not r.get("fd") and r.get("count", 0) > (r.get("tx") or 0)
                     for r in f.inp.ids)
    if not (stuck_fd or fd_failing) or not classic_ok:
        return None
    return finding(
        "fd-frames-destroyed", "error", _("CAN FD frames don't get through"),
        _("Classic frames come through, but this adapter's CAN FD frames do not: a node "
          "that does not take CAN FD (or runs the other ISO / non-ISO mode) destroys every "
          "CAN FD frame with an error frame."),
        [_("Classic frames from other nodes are received.")],
        [_("Make sure every node on the bus takes CAN FD and the same mode: ISO CAN FD "
           "(ISO 11898-1:2015) and non-ISO (Bosch) frames differ in their CRC."),
         _("In the DUT's driver, check that CAN FD and the bit rate switch are enabled "
           "(e.g. FDCAN CCCR.FDOE and BRSE)."),
         _("Check the data bit rate and its sample point on both sides; above 1 Mbit/s "
           "transmitter delay compensation must be on.")])


def _tx_stuck(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if not f.tx.get("stuck") or done & {"no-ack", "bus-off", "bus-off-loop",
                                        "fd-frames-destroyed"}:
        return None
    frame = f.tx.get("stuck_frame") or {}
    since = f.tx.get("stuck_since")
    evidence = []
    if since:
        evidence.append(_("The frame {0} has had no confirmation for {1:.1f} s.").format(
            frame.get("id", "?"), max(0.0, (f.inp.now or time.time()) - float(since))))
    if f.actual.get("listen_only"):
        evidence.append(_("The adapter runs in listen-only mode."))
    return finding(
        "tx-stuck", "warning", _("Frames are stuck in the transmit path"),
        _("The oldest frame inside the adapter has not been confirmed as sent, so nothing "
          "more is handed to the adapter until it is (or until the queue is flushed)."),
        evidence,
        [_("Look at the bus state: a bus-off or listen-only adapter does not send."),
         _("Flush the transmit queue (Flush) to drop what waits.")],
        stuck_frame=frame)


def _errors_only_s(history: list[Sample]) -> float:
    """The longest stretch of the history in which error frames came and not one valid
    frame (seconds): from the first error frame after a valid frame to the last one before
    the next valid frame (some adapters report their error frames in bursts)."""
    best = 0.0
    start: Optional[float] = None
    for a, b in zip(history, history[1:], strict=False):
        if b.rx != a.rx or (a.acked and b.acked and b.tx != a.tx):
            start = None
        elif b.faults > a.faults:
            start = a.t if start is None else start
            best = max(best, b.t - start)
    return best


ERRORS_ONLY_S = 5.0      # a stretch this long of error frames only is no marginal bus


def _bus_errors(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    lim = f.inp.limits
    if f.valid <= 0 or f.errors < lim.min_errors or done & {"bitrate-mismatch", "bus-off-loop"}:
        return None
    ratio = f.errors / (f.valid + f.errors)
    if ratio < lim.error_ratio:
        return None
    stretch = _errors_only_s(f.inp.history)
    if stretch >= ERRORS_ONLY_S:
        explanation = _("Frames get through now, but for {0:.0f} s only error frames came "
                        "and not one valid frame: for that time the nodes most likely ran "
                        "different bit rates (a node, or this adapter, set up anew), or a "
                        "node was cut off.").format(stretch)
    else:
        explanation = _("Frames get through, but {0:.1f} % of the traffic is error frames: "
                        "something is marginal.").format(100 * ratio)
    return finding(
        "bus-errors", "warning", _("Bus errors between valid frames"), explanation,
        [ngettext("{0} error frame and {1} valid frames {2}.",
                  "{0} error frames and {1} valid frames {2}.", f.errors).format(
            f.errors, f.valid, f.period())],
        [_("Give every node a sample point in the same range (75 % to 87.5 % is usual) and "
           "a synchronisation jump width (SJW) of a few quanta."),
         _("Check the nodes' clocks: an internal RC oscillator is often too inaccurate for "
           "CAN; a bit rate 1 to 2 % off breaks long frames first."),
         _("Check the cable: termination at the two ends only, short stubs, twisted pair, "
           "a common ground.")], ratio=round(ratio, 4))


# the highest transmit error counter that missing acknowledgements alone give: they add 8 as
# long as the node is not error passive (ISO 11898-1)
NO_ACK_TEC_MAX = 135


def _error_passive(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    tec, rec = f.tec or 0, f.rec or 0
    if f.lstate != "error-passive" and tec < 128 and rec < 128:
        return None
    if done & {"no-ack", "bus-off", "bus-off-loop", "bitrate-mismatch", "no-valid-frames"}:
        return None
    if f.tec is None and f.rec is None:     # (a Leaf v3 tells the state, not the counters)
        evidence = [_("The adapter reports its state but not its error counters.")]
        if f.tx.get("stuck"):
            evidence.append(_("A frame of its own waits for an acknowledgement."))
        if f.rx > 0:
            evidence.append(ngettext("{0} valid frame came {1}.",
                                     "{0} valid frames came {1}.", f.rx).format(
                f.rx, f.period()))
        return finding(
            "error-passive", "warning", _("Error passive"),
            _("A counter of the adapter is at 128 or more: its own frames failed (no "
              "acknowledgement) or what arrived was broken (another bit rate, a sample "
              "point far off, the wiring). It is error active again once its own frames "
              "go through and it receives good ones."), evidence,
            [_("Make sure another node takes part in the bus and acknowledges."),
             _scan_hint(), _wiring()])
    if tec >= rec and (tec > NO_ACK_TEC_MAX or f.own_now > 0):
        return finding(
            "error-passive", "warning", _("Error passive: this adapter's frames are destroyed"),
            _("The transmit error counter is {0}: frames of this adapter end in errors on the "
              "bus. A missing acknowledgement alone does not raise it above {1}; above 255 the "
              "adapter goes bus-off.").format(tec, NO_ACK_TEC_MAX),
            [_("Transmit error counter {0}, receive error counter {1}.").format(tec, rec)],
            [_("Make sure every node runs the same bit rate and a similar sample point; "
               "a node that sends at another bit rate goes bus-off over and over."),
             _scan_hint(), _wiring()])
    if tec >= rec:
        return finding(
            "error-passive", "warning", _("Error passive without bus-off"),
            _("The transmit error counter is {0}: this adapter's frames keep failing. A "
              "transmitter that gets no acknowledgement stays at 128 (error passive) and "
              "never goes bus-off; it repeats the frame forever.").format(tec),
            [_("Transmit error counter {0}, receive error counter {1}.").format(tec, rec)],
            [_("Make sure another node takes part in the bus and acknowledges."), _wiring()])
    return finding(
        "error-passive", "warning", _("Error passive from receive errors"),
        _("The receive error counter is {0}: what arrives is often broken (another bit "
          "rate, a sample point far off, or a wiring or termination fault).").format(rec),
        [_("Transmit error counter {0}, receive error counter {1}.").format(tec, rec)],
        [_scan_hint(), _wiring()])


def _fd_signs(f: _Facts) -> list[str]:
    """What says that the bus carries CAN FD while this adapter runs classic CAN: CAN FD
    wanted for it, CAN FD frames in the identifier table, error frames at the FDF bit.
    Error frames alone say nothing of CAN FD (a node at another bit rate makes them too)."""
    out = []
    if f.wanted.get("fd") and f.actual and not f.actual.get("fd"):
        out.append(_("CAN FD is wanted for this bus, but the adapter runs classic CAN."))
    fd_ids = [str(r.get("id", "?")) for r in f.inp.ids if r.get("fd")]
    if fd_ids:
        out.append(ngettext("A CAN FD frame was seen on this bus: {0}.",
                            "CAN FD frames were seen on this bus: {0}.", len(fd_ids)).format(
            ", ".join(fd_ids[:5]) + (" …" if len(fd_ids) > 5 else "")))
    if f.fdf_errors:
        out.append(ngettext("{0} error frame reports a form error at a reserved bit, where a "
                            "CAN FD frame has its FDF bit.",
                            "{0} error frames report a form error at a reserved bit, where a "
                            "CAN FD frame has its FDF bit.", f.fdf_errors).format(f.fdf_errors))
    return out


def _classic_on_fd(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if f.fd or f.listen_only or "fd" not in f.caps or f.rx <= 0:
        return None
    if "bus-errors" not in done:
        return None
    signs = _fd_signs(f)
    if not signs:
        return None
    return finding(
        "classic-adapter-on-fd-bus", "warning", _("This adapter may destroy CAN FD frames"),
        _("The adapter runs classic CAN and takes part in the bus. If other nodes send CAN "
          "FD frames, a classic controller answers every one of them with an error frame."),
        [_("Error frames come between valid classic frames."), *signs],
        [_("If the bus uses CAN FD, switch CAN FD on for this bus (and the data bit rate)."),
         _("Or let the adapter only listen: a listening adapter destroys nothing.")])


def _rx_loss_adapter(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    over = f.overruns
    if not over and not f.rx_overflow:
        return None
    evidence = []
    if over:
        evidence.append(ngettext("The driver counted {0} receive overrun {1}.",
                                 "The driver counted {0} receive overruns {1}.", over).format(
            over, f.period()))
    if f.rx_overflow:
        evidence.append(ngettext("{0} error frame reports a controller receive overflow.",
                                 "{0} error frames report a controller receive overflow.",
                                 f.rx_overflow).format(f.rx_overflow))
    return finding(
        "rx-loss-adapter", "warning", _("The adapter lost frames (receive overrun)"),
        _("The adapter's controller or its USB link could not pass every frame on: frames "
          "were lost before they reached the computer."), evidence,
        [_("Lower the bus load, or the load of the computer's USB (a hub, other devices)."),
         _("Over USB/IP, network delays can overrun the adapter: use a short, quiet link.")],
        overruns=over)


def _rx_loss_host(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if f.dropped <= 0:
        return None
    evidence = [ngettext("{0} frame lost {1}.", "{0} frames lost {1}.", f.dropped).format(
        f.dropped, f.period())]
    if f.detail.get("rcvbuf"):
        evidence.append(_("The socket's receive buffer is {0} bytes.").format(
            f.detail["rcvbuf"]))
    return finding(
        "rx-loss-host", "warning", _("Frames were lost between the adapter and ser2netweb"),
        _("The computer did not read the adapter fast enough: the kernel's receive buffer "
          "overflowed (or the driver reported an overrun). These frames are missing from "
          "every client and every recording."), evidence,
        [_("Let the ser2netweb helper raise the receive buffer (it lifts net.core.rmem_max "
           "for this socket)."),
         _("Check the computer's load; fewer or narrower clients on this bus help.")],
        dropped=f.dropped)


def _rx_loss_client(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    h = f.inp.history
    before = h[0].lost if len(h) >= 2 else {}   # (a client that came later lost all of it since)
    slow = []
    for s in f.snap.get("sessions") or []:
        lost = int(s.get("rx_lost") or 0) - before.get(int(s.get("id") or 0), 0)
        if lost > 0:
            slow.append((lost, s))
    if not slow:
        return None
    slow.sort(key=lambda x: -x[0])
    evidence = [ngettext("{0} {1} ({2}): {3} frame dropped.",
                         "{0} {1} ({2}): {3} frames dropped.", lost).format(
        s.get("kind", "?"), s.get("user", "?"), s.get("peer") or "-", lost)
        for lost, s in slow[:5]]
    return finding(
        "rx-loss-client", "warning", _("A client could not keep up"),
        _("ser2netweb received the frames, but a client did not take them fast enough, so "
          "the oldest of its frames were dropped (the ring buffer still has them)."),
        evidence,
        [_("Give that client filters, or a faster network link."),
         _("For a complete record, use the recording on the server.")],
        sessions=[s.get("id") for _lost, s in slow])


def _tx_expired(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if f.expired <= 0:
        return None
    return finding(
        "tx-expired", "warning", _("Frames were given up before they could be sent"),
        _("Frames waited longer than the bus's maximum age (tx.max_age_ms) in ser2netweb's "
          "queue: the bus was too busy, stuck, or the frames came faster than it carries "
          "them."),
        [ngettext("{0} frame given up {1}.", "{0} frames given up {1}.", f.expired).format(
            f.expired, f.period())],
        [_("Send less, or with gaps; or raise tx.max_age_ms."),
         _("If the transmit path is stuck, fix that first (see the other findings).")],
        expired=f.expired)


def _bus_load(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    lim = f.inp.limits
    load = float(f.rates.get("load_percent") or 0)
    if load < lim.load_warn:
        return None
    rated = []
    for r in f.inp.ids:
        avg = r.get("period_avg_ms")
        if avg and not r.get("timeout"):
            rated.append((1000.0 / avg, r.get("id", "?")))
    rated.sort(reverse=True)
    evidence = [_("Bus load {0:.1f} %.").format(load)]
    if rated:
        evidence.append(_("Most frequent: {0}.").format(", ".join(
            f"{ident} ({rate:.0f}/s)" for rate, ident in rated[:5])))
    return finding(
        "bus-load-high", "error" if load >= lim.load_error else "warning",
        _("The bus is very busy"),
        _("At this load, frames with low priority (high identifiers) wait longer and "
          "periodic frames jitter; near 100 % the lowest priorities may not get through "
          "at all."), evidence,
        [_("Look for a node that sends far more often than it should (a babbling node)."),
         _("Hold generated traffic back with tx.max_load_percent."),
         _("Long payloads: CAN FD with the bit rate switch takes less bus time.")],
        load_percent=load)


def _ids_silent(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    lim = f.inp.limits
    silent = [r for r in f.inp.ids if r.get("timeout") and r.get("count", 0) >= lim.silent_min_count
              and r.get("period_avg_ms") and r["period_avg_ms"] <= lim.silent_max_period_ms
              and (r.get("tx") or 0) < r.get("count", 0)]
    if not silent:
        return None
    regular = [r for r in f.inp.ids if r.get("count", 0) >= lim.silent_min_count
               and (r.get("tx") or 0) < r.get("count", 0)]
    silent.sort(key=lambda r: r.get("age_ms") or 0)
    evidence = [_("{0}: every {1:.0f} ms before, nothing for {2:.1f} s.").format(
        r.get("id"), r["period_avg_ms"], (r.get("age_ms") or 0) / 1000) for r in silent[:8]]
    whole = len(silent) == len(regular) and float(f.rates.get("rx_fps") or 0) == 0
    ages = [float(r.get("age_ms") or 0) for r in silent]
    together = len(silent) > 1 and max(ages) - min(ages) <= 2 * max(
        r["period_avg_ms"] for r in silent)
    if whole:
        explanation = _("Nothing comes in any more from any node that used to send. The "
                        "whole bus went quiet, or this adapter lost it.")
    elif together:
        explanation = _("These identifiers stopped at about the same time: probably one "
                        "node stopped sending (reset, bus-off, power).")
    else:
        explanation = _("These identifiers came regularly and stopped.")
    return finding(
        "ids-silent", "warning", ngettext("{0} identifier stopped arriving",
                                          "{0} identifiers stopped arriving",
                                          len(silent)).format(len(silent)),
        explanation, evidence,
        [_("Check the node that sends them: is it running, powered, not bus-off?"),
         _("A node that resets (watchdog, brown-out) stops for a moment and comes back.")]
        + ([_wiring()] if whole else []),
        ids=[r.get("id") for r in silent])


def _node_vanishes(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    back = {can_id: n for can_id, n in f.inp.returns.items() if n >= 2}
    if not back:
        return None
    shown = sorted(back.items(), key=lambda kv: -kv[1])[:8]
    return finding(
        "node-vanishes", "warning", _("Identifiers disappear and come back"),
        _("These identifiers stopped and came back several times: the node that sends them "
          "may be going bus-off and restarting, resetting, or have a loose contact."),
        [_("{0}: came back {1} times.").format(fmt_id(can_id), n) for can_id, n in shown],
        [_("Watch that node's error counters or its reset cause."), _wiring()],
        ids=[fmt_id(can_id) for can_id, _n in shown])


# the settings that settings_differ() compares, by the names ip link has for them
_SETTING_NAMES = {
    "bitrate": "bitrate", "sample_point": "sample-point", "sjw": "sjw", "fd": "fd",
    "fd_non_iso": "fd-non-iso", "data_bitrate": "dbitrate",
    "data_sample_point": "dsample-point", "data_sjw": "dsjw", "listen_only": "listen-only",
    "one_shot": "one-shot", "restart_ms": "restart-ms", "berr_reporting": "berr-reporting",
    "cc_len8_dlc": "cc-len8-dlc", "loopback": "loopback", "presume_ack": "presume-ack",
    "triple_sampling": "triple-sampling", "tdc_mode": "tdc-mode", "tdcv": "tdcv",
    "tdco": "tdco", "tdcf": "tdcf"}


def _differences(wanted: dict[str, Any], actual: dict[str, Any]) -> list[tuple[str, str, str]]:
    """(name, wanted, what the adapter has) of each setting that differs, as
    hub.settings_differ() compares them."""
    from .hub import bit_rates, settings_differ
    known = {x.name for x in fields(BusSettings)}
    if not actual or not wanted:
        return []
    has = BusSettings(**{k: v for k, v in actual.items() if k in known})
    # (segments decide the bit rates: compared as the rates they make)
    rates = bit_rates(BusSettings(**{k: v for k, v in wanted.items() if k in known}))
    wanted = {**wanted, "bitrate": rates[0], "data_bitrate": rates[1]}
    segments = {"bitrate": {"tq": 0}, "data_bitrate": {"data_tq": 0}}

    def text(v: Any) -> str:
        if isinstance(v, bool):
            return _("on") if v else _("off")
        return f"{100 * v:.1f} %" if isinstance(v, float) else str(v) or "-"

    out = []
    for key, name in _SETTING_NAMES.items():
        if key in wanted and settings_differ(
                replace(has, **{**segments.get(key, {}), key: wanted[key]}), has):
            out.append((name, text(wanted[key]), text(getattr(has, key))))
    return out


def _settings_differ(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    warning = f.settings.get("warning") or ""
    if not f.settings.get("manage") or not (f.settings.get("differs") or warning):
        return None
    evidence = [_("Wanted: {0}.").format(_short(f.wanted)),
                _("The adapter runs: {0}.").format(_short(f.actual))]
    evidence += [_("Differs: {0} (wanted {1}, the adapter has {2}).").format(*x)
                 for x in _differences(f.wanted, f.actual)
                 # (one whose driver says it lacks that mode can't report more)
                 if x[0] != "berr-reporting" or "ctrlmode_supported" not in f.detail
                 or x[0] in f.caps]
    if warning:
        evidence.append(warning)
    evidence += [str(w) for w in (f.detail.get("warnings") or [])][:3]
    if f.detail.get("init_access") is False:
        explanation = _("Another program opened the Kvaser channel first and holds its "
                        "settings (CANlib's init access): CANlib silently ignores the bit "
                        "rate and modes any other program sets.")
        tips = [_("Close the other program (CanKing, another CANlib tool) or set the same "
                  "bit rate there, then restart this bus."),
                _("Or start ser2netweb first, so it gets the init access.")]
    elif "helper" in warning or "permit" in warning.lower():
        explanation = _("ser2netweb may not change this interface's settings: changing a "
                        "SocketCAN link needs CAP_NET_ADMIN.")
        tips = [_("Install and start the ser2netweb helper, which sets CAN links up on "
                  "ser2netweb's behalf."),
                _("Or set the link up by hand with ip link, and switch bus.manage off.")]
    else:
        explanation = _("The adapter runs other settings than this bus asks for.")
        tips = [_("Apply the settings again, or check what else changes the adapter.")]
    return finding("settings-differ", "warning", _("The adapter does not run the wanted "
                                                   "settings"),
                   explanation, evidence, tips, wanted=f.wanted, actual=f.actual)


def _berr_off(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if f.berr or not ((f.tec or 0) or (f.rec or 0)) or f.error_frames:
        return None
    return finding(
        "berr-reporting-off", "info", _("Bus errors are not reported"),
        _("The error counters are not 0, but bus error frames are switched off "
          "(berr-reporting): only state changes show."),
        [_("Transmit error counter {0}, receive error counter {1}.").format(
            f.tec or 0, f.rec or 0)],
        [_("Switch berr-reporting on to see every bus error (Kvaser on Linux: 6.14 or "
           "later).")])


def _test_modes(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    """The adapter runs a mode for driver tests that changes what the bus sees of it:
    loopback (it is off the bus) or presume-ack (its frames count as sent unacknowledged)."""
    run = f.actual or f.wanted
    modes = [mode for key, mode in (("loopback", "loopback"), ("presume_ack", "presume-ack"))
             if run.get(key)]
    if not modes:
        return None
    if run.get("loopback"):
        explanation = _("The adapter is in loopback mode: what it sends comes back to it and "
                        "nothing goes onto the bus, and it neither receives nor acknowledges "
                        "the other nodes' frames.")
    else:
        explanation = _("The adapter presumes acknowledgement: a frame of its own that no "
                        "other node acknowledges counts as sent, with no error.")
    return finding("test-modes", "info", _("The adapter runs a test mode"), explanation,
                   [_("Modes on: {0}.").format(", ".join(modes))],
                   [_("Switch it off in the bus's settings when the adapter should take part "
                      "in the bus as a node.")], modes=modes)


TROUBLE = {"bus-off", "bus-off-loop", "bitrate-mismatch", "no-ack", "no-valid-frames",
           "bus-errors", "error-passive", "tx-stuck", "fd-frames-destroyed"}


def _earlier_trouble(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    """The last minute is clean but the minutes kept before it were not: an intermittent
    fault would leave no trace once the bus is healthy again."""
    h = f.inp.earlier
    if done & TROUBLE or len(h) < 2:
        return None
    first, last = h[0], h[-1]
    if first.driver_bus_offs is not None and last.driver_bus_offs is not None:
        bus_offs = last.driver_bus_offs - first.driver_bus_offs
    else:
        bus_offs = last.bus_off - first.bus_off
    errors = last.faults - first.faults
    stretch = _errors_only_s(h)
    if bus_offs <= 0 and errors < f.inp.limits.min_errors and stretch < ERRORS_ONLY_S:
        return None
    seen = h + list(f.inp.history)
    ended = max((b.t for a, b in zip(seen, seen[1:], strict=False)
                 if b.faults > a.faults or b.bus_off > a.bus_off), default=last.t)
    ago = max(0.0, (f.inp.now if f.inp.steady is None else f.inp.steady) - ended)
    evidence = []
    if bus_offs > 0:
        evidence.append(ngettext("{0} bus-off.", "{0} bus-offs.", bus_offs).format(bus_offs))
    if errors > 0:
        evidence.append(ngettext("{0} error frame.", "{0} error frames.", errors).format(
            errors))
    if stretch >= ERRORS_ONLY_S:
        evidence.append(_("For {0:.0f} s only error frames came, not one valid frame: a "
                          "bit rate that differed for a while, or a node cut off.").format(
            stretch))
    evidence.append(_("The last error came {0:.0f} s ago.").format(ago))
    return finding(
        "earlier-trouble", "info", _("Trouble earlier, over now"),
        _("The last minute is clean, but the minutes before it were not. An intermittent "
          "fault looks like this: a loose contact, a node that resets, a bit rate changed "
          "for a while."), evidence,
        [_("Look at the trace and the bus's log around that time."),
         _("Arm a capture with an error-frame or state trigger to catch it next time.")],
        bus_offs=bus_offs, errors=errors, ago_s=round(ago, 1))


def _acks_every_frame(f: _Facts, done: set[str]) -> Optional[dict[str, Any]]:
    if f.listen_only or f.rx <= 0 or len(f.inp.ids) > f.inp.limits.bench_ids:
        return None
    if any(code for code in done if code not in ("bus-load-high",)):
        return None
    return finding(
        "acks-every-frame", "info", _("This adapter acknowledges every frame"),
        _("It takes part in the bus, so every frame on it is acknowledged by this adapter. "
          "A node that works only while the adapter (or an analyzer) is connected has no "
          "other partner that acknowledges."), [],
        [_("To see whether another node acknowledges, let the adapter only listen for a "
           "moment: valid frames then mean another node acknowledged them.")])


# ---------------------------------------------------------------------------- health
def kernel_version(release: str) -> tuple[int, ...]:
    """(6, 8, 0) of "6.8.0-45-generic"; () when it can't be read."""
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", release or "")
    if not m:
        return ()
    return tuple(int(x) for x in m.groups(default="0"))


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _module_files(modules_dir: str, release: str) -> tuple[str, str]:
    base = os.path.join(modules_dir, release)
    return _read(os.path.join(base, "modules.dep")), _read(os.path.join(base, "modules.builtin"))


def blacklist_entries(dirs: tuple[str, ...] = MODPROBE_DIRS,
                      names: tuple[str, ...] = KERNEL_MODULES) -> list[dict[str, Any]]:
    """`blacklist <module>` and `install <module> /bin/false` lines for the CAN modules
    in the modprobe configuration: each file once (/lib is often a link to /usr/lib), and
    not one that a file of the same name in an earlier folder replaces, as modprobe reads
    them."""
    out = []
    read: set[str] = set()
    for d in dirs:
        for path in sorted(glob.glob(os.path.join(d, "*.conf"))):
            if os.path.basename(path) in read:
                continue
            read.add(os.path.basename(path))
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                continue
            for n, line in enumerate(lines, 1):
                words = line.split("#", 1)[0].split()
                if len(words) >= 2 and words[1].replace("-", "_") in names and (
                        words[0] == "blacklist" or (words[0] == "install" and any(
                            w.endswith(("/false", "/true")) for w in words[2:]))):
                    out.append({"file": path, "line": n, "module": words[1].replace("-", "_"),
                                "text": line.strip()})
    return out


def usb_adapters(sysfs: str = "/sys") -> list[dict[str, Any]]:
    """Kvaser USB devices: product, serial, the driver bound to them, their network
    interfaces, whether they come over USB/IP."""
    out = []
    for dev in sorted(glob.glob(os.path.join(sysfs, "bus", "usb", "devices", "*"))):
        if ":" in os.path.basename(dev) or _read(os.path.join(dev, "idVendor")) != KVASER_VENDOR:
            continue
        pid = _read(os.path.join(dev, "idProduct")).lower()
        drivers, nets = set(), []
        for intf in sorted(glob.glob(dev + ":*")):
            drv = os.path.join(intf, "driver")
            if os.path.exists(drv):
                drivers.add(os.path.basename(os.path.realpath(drv)))
            nets += sorted(os.path.basename(p) for p in glob.glob(os.path.join(intf, "net", "*")))
        known = KVASER_PRODUCTS.get(pid)
        bound = os.path.join(dev, "driver")   # the device's own driver: usbip-host = lent out
        dev_driver = os.path.basename(os.path.realpath(bound)) if os.path.exists(bound) else ""
        out.append({"path": os.path.basename(dev), "vendor": KVASER_VENDOR, "product_id": pid,
                    "name": known[0] if known else _read(os.path.join(dev, "product"))
                    or "Kvaser device",
                    "product": _read(os.path.join(dev, "product")),
                    "serial": _read(os.path.join(dev, "serial")),
                    "firmware": _read(os.path.join(dev, "bcdDevice")),
                    "drivers": sorted(drivers), "interfaces": nets,
                    "via_usbip": "vhci_hcd" in os.path.realpath(dev),
                    "lent": dev_driver == "usbip-host",
                    "min_kernel": ".".join(map(str, known[1])) if known else ""})
    return out


def _af_can() -> tuple[bool, str]:
    """Whether this process may open a CAN socket (the can_raw module, the service's
    RestrictAddressFamilies)."""
    if sys.platform != "linux":
        return False, "not Linux"
    import errno
    import socket
    try:
        sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    except OSError as e:
        return False, errno.errorcode.get(e.errno or 0, str(e))
    sock.close()
    return True, ""


def _net_admin() -> bool:
    if sys.platform == "win32":
        return False
    if os.geteuid() == 0:
        return True
    for line in _read("/proc/self/status").splitlines():
        if line.startswith("CapEff:"):
            try:
                return bool(int(line.split()[1], 16) & (1 << 12))
            except (IndexError, ValueError):
                return False
    return False


def _helper_available() -> bool:
    try:
        from . import helperclient
    except ImportError:
        return False
    try:
        return helperclient.get() is not None
    except Exception:
        return False


def _python_can() -> dict[str, Any]:
    try:
        from . import pythoncan
    except ImportError as e:
        return {"available": False, "problem": str(e)}
    problem = pythoncan.problem()
    return {"available": not problem, "problem": problem}


def open_adapters(links: Optional[list[Any]]) -> list[dict[str, Any]]:
    """The health report's `adapters_open`: name, hardware, driver and firmware of the
    adapters the running buses have open (their LinkInfo)."""
    out = []
    for link in links or []:
        detail = getattr(link, "detail", {}) or {}
        if detail.get("firmware") or getattr(link, "hardware", ""):
            out.append({"name": getattr(link, "name", ""),
                        "hardware": getattr(link, "hardware", ""),
                        "driver": detail.get("driver", ""),
                        "firmware": detail.get("firmware", "")})
    return out


def health_report(*, sysfs: str = "/sys", modules_dir: str = "/lib/modules",
                  modprobe_dirs: tuple[str, ...] = MODPROBE_DIRS,
                  release: Optional[str] = None, plat: Optional[str] = None,
                  adapters: Optional[Callable[[], list[dict[str, Any]]]] = None,
                  links: Optional[list[Any]] = None,
                  af_can: Optional[Callable[[], tuple[bool, str]]] = None,
                  helper: Optional[Callable[[], bool]] = None,
                  net_admin: Optional[Callable[[], bool]] = None,
                  python_can: Optional[Callable[[], dict[str, Any]]] = None) -> dict[str, Any]:
    """The computer's CAN side at a glance, with findings (diagnose()'s shape). Blocking
    (reads /sys and /lib/modules, may ask python-can): call it from a worker thread. The
    keyword arguments are the places and probes it uses (tests give their own).
    `links`: the LinkInfo of open adapters, for their driver and firmware."""
    plat = plat or sys.platform
    report: dict[str, Any] = {"platform": plat, "python": platform.python_version(),
                              "time": time.time()}
    findings: list[dict[str, Any]] = []
    report["adapters_open"] = open_adapters(links)
    pc = (python_can or _python_can)()
    report["python_can"] = pc
    if not plat.startswith("linux"):
        if not pc.get("available"):
            findings.append(finding(
                "python-can-missing", "error", _("python-can is not available"),
                _("On this computer CAN adapters are used through python-can (and Kvaser's "
                  "CANlib for Kvaser adapters)."), [pc.get("problem") or ""],
                [_("Install python-can (pip install python-can) and Kvaser's CANlib "
                   "(Kvaser Drivers for Windows).")]))
        report["findings"] = findings
        return report
    rel = release if release is not None else platform.release()
    version = kernel_version(rel)
    report["kernel"] = {"release": rel, "version": list(version)}
    ok, why = (af_can or _af_can)()
    report["af_can"] = {"ok": ok, "error": why}
    dep, builtin = _module_files(modules_dir, rel)
    # (a service with ProtectKernelModules can't read the lists: then a module that is not
    # loaded may well be installed, its `available` is None)
    seen = bool(dep or builtin)
    modules = {}
    for name in KERNEL_MODULES:
        file_name = name.replace("_", "[_-]")
        present = bool(re.search(rf"/{file_name}\.ko", dep)) or bool(
            re.search(rf"/{file_name}\.ko", builtin))
        loaded = os.path.isdir(os.path.join(sysfs, "module", name))
        modules[name] = {"loaded": loaded,
                         "available": True if present or loaded else False if seen else None,
                         "builtin": bool(re.search(rf"/{file_name}\.ko", builtin))}
    report["modules"] = modules
    linuxcan = [m for m in LINUXCAN_MODULES if os.path.isdir(os.path.join(sysfs, "module", m))]
    report["linuxcan"] = {"loaded": linuxcan}
    blocked = blacklist_entries(modprobe_dirs)
    report["blacklist"] = blocked
    usb = usb_adapters(sysfs)
    report["usb"] = usb
    try:
        report["interfaces"] = (adapters or _socketcan_adapters)()
    except Exception as e:
        report["interfaces"] = []
        report["interfaces_error"] = str(e)
    helper_ok = (helper or _helper_available)()
    admin = (net_admin or _net_admin)()
    report["helper"] = {"available": helper_ok, "net_admin": admin}

    if not ok:
        findings.append(finding(
            "af-can-blocked", "error", _("CAN sockets can't be opened"),
            _("This process may not open a CAN socket ({0}): the can_raw module is missing, "
              "or the service may not use AF_CAN.").format(why),
            [],
            [_("Load the CAN modules: modprobe can_raw (the service itself may not load "
               "modules)."),
             _("A systemd unit must list AF_CAN in RestrictAddressFamilies; ser2netweb's "
               "own units do.")]))
    for entry in blocked:
        findings.append(finding(
            "module-blacklisted", "error" if entry["module"] == "kvaser_usb" else "warning",
            _("The {0} driver is blacklisted").format(entry["module"]),
            _("Kvaser's linuxcan (CANlib for Linux) blacklists the kernel's kvaser_usb "
              "driver when it is installed: Kvaser adapters then get no SocketCAN "
              "interface (can0).") if entry["module"] == "kvaser_usb" else
            _("A modprobe file keeps this CAN module from loading."),
            [_("{0}, line {1}: {2}").format(entry["file"], entry["line"], entry["text"])],
            [_("To use SocketCAN, remove that line (and Kvaser's linuxcan drivers), then "
               "re-plug the adapter."),
             _("Or keep linuxcan and use the python-can backend with the kvaser interface "
               "(CANlib).")]))
    if linuxcan:
        findings.append(finding(
            "linuxcan-driver", "warning", _("Kvaser's linuxcan drivers are loaded"),
            _("Kvaser adapters are driven by CANlib here ({0}), not by SocketCAN: they have "
              "no can0 interface.").format(", ".join(linuxcan)), [],
            [_("Use the python-can backend with the kvaser interface for these adapters, or "
               "uninstall linuxcan to use SocketCAN.")]))
    for dev in usb:
        need = KVASER_PRODUCTS.get(dev["product_id"], ("", ()))[1]
        if dev["interfaces"] or dev.get("lent"):   # (lent: usbip-host has it, on purpose)
            continue
        if need and version and version < need:
            findings.append(finding(
                "kernel-too-old", "error",
                _("Linux {0} does not know the {1}").format(rel, dev["name"]),
                _("The kernel's kvaser_usb driver supports the {0} from Linux {1} on; this "
                  "computer runs {2}.").format(dev["name"], ".".join(map(str, need)), rel),
                [_("USB {0}:{1} at {2}, no driver bound.").format(
                    dev["vendor"], dev["product_id"], dev["path"])],
                [_("Use Linux {0} or later (Ubuntu 24.04: the HWE kernel).").format(
                    ".".join(map(str, need))),
                 _("Or install Kvaser's own SocketCAN drivers for this kernel, or Kvaser's "
                   "linuxcan with the python-can backend.")],
                usb=dev))
        elif not dev["drivers"] or "kvaser_usb" not in dev["drivers"]:
            if linuxcan or blocked:
                continue
            findings.append(finding(
                "module-missing", "error", _("No driver for the {0}").format(dev["name"]),
                _("The adapter is plugged in, but no CAN driver took it: the kvaser_usb module "
                  "is missing or not loaded.") if not modules["kvaser_usb"]["available"] else
                _("The adapter is plugged in, but no CAN driver took it."),
                [_("USB {0}:{1} at {2}.").format(dev["vendor"], dev["product_id"],
                                                  dev["path"])],
                [_("Install the kernel's extra modules (Ubuntu: linux-modules-extra-{0}) and "
                   "re-plug the adapter.").format(rel),
                 _("Then check that it appears: ip -details link show")], usb=dev))
    if version and version < (6, 9) and not any(KVASER_PRODUCTS.get(d["product_id"])
                                                  for d in usb):
        findings.append(finding(
            "kernel-old-for-leaf-v3", "info", _("A Kvaser Leaf v3 needs Linux 6.9"),
            _("This computer runs Linux {0}; the kernel's driver knows the Kvaser Leaf v3 "
              "from 6.9 on.").format(rel), [],
            [_("Use Linux 6.9 or later before plugging in a Leaf v3.")]))
    if not helper_ok and not admin:
        findings.append(finding(
            "no-helper", "info", _("ser2netweb can't change CAN interfaces by itself"),
            _("Setting a bit rate, restarting a bus-off adapter or flushing its queue needs "
              "CAP_NET_ADMIN; neither ser2netweb nor the ser2netweb helper has it here."),
            [],
            [_("Install and start the ser2netweb helper, or set the interfaces up with ip "
               "link (and switch bus.manage off).")]))
    report["findings"] = _sorted(findings)
    return report


def _socketcan_adapters() -> list[dict[str, Any]]:
    from .socketcan import adapters
    return [dict(a) for a in adapters()]


def health_lines(report: dict[str, Any]) -> list[str]:
    """The health report as lines for the log (in the current language: English at
    start-up)."""
    lines = []
    kernel = report.get("kernel") or {}
    if kernel:
        mods = report.get("modules") or {}
        kv = mods.get("kvaser_usb") or {}
        lines.append("CAN: Linux {0}, kvaser_usb {1}, helper {2}".format(
            kernel.get("release", "?"),
            "loaded" if kv.get("loaded") else "available" if kv.get("available") else
            "missing" if kv.get("available") is not None else
            "not loaded (which modules are installed can't be seen from here)",
            "yes" if (report.get("helper") or {}).get("available") else "no"))
    else:   # (elsewhere the adapters are python-can's: a line even when all is well)
        lines.append("CAN: {0}, python-can {1}".format(
            report.get("platform", "?"),
            "available" if (report.get("python_can") or {}).get("available") else "missing"))
    for dev in report.get("usb") or []:
        where = ", ".join(dev["interfaces"]) or (
            "lent out over USB/IP" if dev.get("lent") else "no interface")
        lines.append("CAN: USB {0}:{1} {2} serial {3} at {4}: {5}{6}".format(
            dev["vendor"], dev["product_id"], dev["name"], dev["serial"] or "-", dev["path"],
            where, " (a lent adapter, through USB/IP)" if dev.get("via_usbip") else ""))
    for item in report.get("findings") or []:
        lines.append(f"CAN: {item['severity']}: {item['title']}")
    return lines

