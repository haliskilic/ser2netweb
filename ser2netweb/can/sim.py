"""A simulated CAN bus that follows the rules of CAN, in this process: for the tests, and
offered as a demo adapter (backend "sim").

vcan cannot show what makes CAN hard to share: a transmit queue that only empties when
somebody acknowledges, error counters and states, bit timing. This bus has them, in real
time and at the configured bit rates:

- A frame occupies the bus for frame_bits / bit rate (the data phase at the data bit rate).
  One thread per bus moves the frames.
- When the bus goes idle, the nodes that have a frame waiting compete: the lowest
  identifier wins (as the bits of the arbitration field compare: a base identifier before
  an extended one with the same base, a data frame before a remote request, a classic
  frame before a CAN FD one).
- A frame is acknowledged when at least one other node is on the bus, not listening only,
  at the same nominal bit rate (for a CAN FD frame: with CAN FD on, and for one with the bit
  rate switch, at the same data bit rate).
- Not acknowledged: the transmitter tries again, its transmit error counter (TEC) +8 per
  attempt while it is error active; from 128 on it is error passive and the counter stays
  (ISO 11898-1's exception for acknowledgement errors): a node alone on the bus retries
  forever and never goes bus-off. In one-shot mode it does not retry: the frame comes back
  as an echo directly after an error frame, as Kvaser's driver reports it.
- An active node at another bit rate (or a classic-only one, for a CAN FD frame) destroys
  every attempt: TEC +8 each, up to bus-off; that node's REC rises to 128 and stays there.
  Nobody receives the frame.
- Bus-off: the node sends nothing; after restart_ms (or restart()) it is error active
  again with both counters 0, and the frames it had waiting are gone.
- A frame that went out: TEC -1, every receiver's REC -1.
- Error frames (linux/can/error.h layout, counters in data[6..7]) for bus errors go to the
  nodes with berr_reporting; state changes are reported to the node whatever that switch
  says, as Linux does.
- Each node's transmit queue is first in, first out, as deep as a Kvaser Leaf's (128 frames
  in the device and 10 in the kernel by default); beyond it send() raises TxQueueFull.
  flush_tx() empties it.
- The modes for driver tests: in loopback mode a node is off the bus (it neither sends nor
  receives nor acknowledges) and each frame it sends comes back to it at once, as the echo
  and as a received frame; with presume-ack a frame nobody acknowledges counts as sent; a
  CAN FD frame between a node in the ISO format and one in the non-ISO format (fd-non-iso)
  fails the CRC check and is destroyed with an error frame; a classic frame of 8 bytes
  carries its DLC of 9..15 only from and to a node with cc-len8-dlc (else DLC 8); triple
  sampling and transmitter delay compensation are taken and change nothing.

Tests add scripted peers with SimNode, break frames with SimBus.inject_error() and queue
frames on several nodes at once with SimBus.hold()."""
from __future__ import annotations

import dataclasses
import threading
import time
from collections import deque
from typing import Any, Callable, Iterable, Optional

from .backend import (TDC_MAX, TEST_MODES, AdapterMissing, BackendError, BusSettings, LinkInfo,
                      NotSupported, RawRx, TxQueueFull, fd_consistent, unsupported)
from .errors import (CAN_ERR_ACK, CAN_ERR_BUSERROR, CAN_ERR_BUSOFF, CAN_ERR_CRTL,
                     CAN_ERR_CRTL_ACTIVE, CAN_ERR_CRTL_RX_PASSIVE, CAN_ERR_CRTL_RX_WARNING,
                     CAN_ERR_CRTL_TX_PASSIVE, CAN_ERR_CRTL_TX_WARNING, CAN_ERR_LOSTARB,
                     CAN_ERR_PROT, CAN_ERR_PROT_BIT, CAN_ERR_PROT_FORM, CAN_ERR_PROT_LOC_ACK,
                     CAN_ERR_PROT_LOC_CRC_SEQ, CAN_ERR_PROT_LOC_RES0, CAN_ERR_PROT_LOC_RES1,
                     CAN_ERR_PROT_TX, CAN_ERR_PROT_UNSPEC, CAN_ERR_RESTARTED, error_frame,
                     state_of)
from .frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK,
                    F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, frame_bits)

DEFAULT_QUEUE = 128 + 10   # a Kvaser Leaf: 128 frames in the device, txqueuelen 10
RX_BUFFER = 200_000        # frames a SimBackend keeps for recv() before it drops (and counts)
CLOCK_HZ = 80_000_000      # what link_info() reports as the controller's clock
# the modes a simulated adapter has (the driver-test modes and TDC too)
MODES = frozenset({"fd", "listen-only", "one-shot", "berr-reporting",
                   *(mode for _attr, mode in TEST_MODES), "tdc-auto", "tdc-manual"})
CAPS = MODES | {"hw-timestamps", "tx-flush"}
# the ranges of its TDC values (as Linux's IFLA_CAN_TDC gives them: an M_CAN's)
TDC_LIMITS = {"tdcv_min": 0, "tdcv_max": TDC_MAX, "tdco_min": 0, "tdco_max": TDC_MAX,
              "tdcf_min": 0, "tdcf_max": TDC_MAX}
_RAW_DLC_BITS = 0x0F << F_RAW_DLC_SHIFT


def arbitration_key(can_id: int, flags: int) -> int:
    """A number that orders frames as CAN arbitration does: the lower one wins."""
    fdf = 1 if flags & F_FD else 0
    rtr = 1 if can_id & CAN_RTR_FLAG and not fdf else 0  # (a CAN FD frame has RRS, dominant)
    if can_id & CAN_EFF_FLAG:
        ident = can_id & CAN_EFF_MASK
        # base identifier, SRR and IDE (both recessive), the 18 extension bits, RTR
        bits = ((ident >> 18) << 21) | (1 << 20) | (1 << 19) | ((ident & 0x3FFFF) << 1) | rtr
    else:
        # base identifier, RTR, IDE (dominant); nothing after it competes before FDF
        bits = ((can_id & CAN_SFF_MASK) << 21) | (rtr << 20)
    return (bits << 1) | fdf


def _default_sample_point(bitrate: int) -> float:
    # what Linux's can_calc_bittiming picks (CiA 301)
    if bitrate > 800_000:
        return 0.75
    if bitrate > 500_000:
        return 0.8
    return 0.875


def resolved(settings: BusSettings) -> BusSettings:
    """The settings a controller would really run: a bit rate from explicit segments, the
    sample points and jump widths it picks itself where they are left 0."""
    s = dataclasses.replace(fd_consistent(settings))
    if s.tq and s.phase_seg2:
        quanta = 1 + s.prop_seg + s.phase_seg1 + s.phase_seg2
        s.bitrate = round(1e9 / (s.tq * quanta))
        s.sample_point = round((1 + s.prop_seg + s.phase_seg1) / quanta, 3)
    if s.data_tq and s.data_phase_seg2:
        quanta = 1 + s.data_prop_seg + s.data_phase_seg1 + s.data_phase_seg2
        s.data_bitrate = round(1e9 / (s.data_tq * quanta))
        s.data_sample_point = round((1 + s.data_prop_seg + s.data_phase_seg1) / quanta, 3)
    if not s.sample_point:
        s.sample_point = _default_sample_point(s.bitrate)
    if not s.sjw:
        s.sjw = 1
    if not s.fd:
        s.data_sample_point, s.data_sjw = 0.0, 0
    else:
        s.data_sample_point = s.data_sample_point or _default_sample_point(s.data_bitrate)
        s.data_sjw = s.data_sjw or 1
    return s


def settings_of(section: Any) -> BusSettings:
    """The BusSettings fields of `section` (a BusSettings or a config section built on it)."""
    return BusSettings(**{f.name: getattr(section, f.name)
                          for f in dataclasses.fields(BusSettings)})


class _Tx:
    """A frame in a node's transmit queue."""
    __slots__ = ("can_id", "flags", "length", "data", "queued_at")

    def __init__(self, can_id: int, flags: int, length: int, data: bytes) -> None:
        self.can_id, self.flags, self.length, self.data = can_id, flags, length, data
        self.queued_at = time.monotonic()


Deliver = Callable[[list[RawRx]], None]


class _Node:
    """One controller on a SimBus (a SimBackend or a SimNode drives it). Everything here is
    guarded by the bus's lock."""

    def __init__(self, bus: SimBus, name: str, settings: BusSettings, queue_depth: int,
                 deliver: Deliver, on_unplug: Optional[Callable[[], None]] = None) -> None:
        self.bus = bus
        self.name = name
        self.settings = resolved(settings)
        self.queue_depth = queue_depth
        self.queue: deque[_Tx] = deque()
        self.deliver = deliver
        self.on_unplug = on_unplug   # None: not an adapter SimBus.set_present() unplugs
        self.online = True
        self.tec = 0
        self.rec = 0
        self.state = "error-active"
        self.bus_off_at = 0.0
        self.restarts = 0
        self.bus_errors = 0
        self.arbitration_lost = 0
        self.tx_frames = 0
        self.rx_frames = 0
        self.tx_dropped = 0          # dropped without an echo: listen-only, CAN FD off, flushed
        # the adapter's own clock counts from here; perf_counter: the monotonic clock of
        # Python 3.12 and older on Windows ticks in 15.6 ms steps, an adapter's in µs
        self.hw_epoch = time.perf_counter_ns()

    def can_send(self) -> bool:
        return (self.online and self.state != "bus-off" and bool(self.queue)
                and not self.settings.listen_only and not self.settings.loopback)

    def listening(self) -> bool:
        """On the bus: it receives, and acknowledges unless it only listens (a node in
        loopback mode is off the bus)."""
        return self.online and self.state != "bus-off" and not self.settings.loopback

    def dlc_flags(self, flags: int) -> int:
        """`flags` as this node's controller reads or writes them: a DLC of 9..15 only with
        cc-len8-dlc (else the frame carries DLC 8)."""
        return flags if self.settings.cc_len8_dlc else flags & ~_RAW_DLC_BITS

    def raw(self, can_id: int, flags: int, length: int, data: bytes, own: bool) -> RawRx:
        # (never 0: that means "no hardware time stamp")
        return RawRx(time.time_ns(), max(1, time.perf_counter_ns() - self.hw_epoch), can_id,
                     flags, length, data, own, 0)

    def error(self, classes: int, **kw: int) -> RawRx:
        can_id, data = error_frame(classes, tec=self.tec, rec=self.rec, **kw)
        return self.raw(can_id, 0, len(data), data, False)

    def reset(self) -> int:
        """Back to error active with both counters 0; returns the frames dropped."""
        dropped = len(self.queue)
        self.queue.clear()
        self.tx_dropped += dropped
        self.tec = self.rec = 0
        self.state = "error-active"
        return dropped


class _Out:
    """What one step of the bus hands to the nodes, in order, once the lock is released."""

    def __init__(self) -> None:
        self.items: list[tuple[_Node, list[RawRx]]] = []
        self._index: dict[int, list[RawRx]] = {}

    def put(self, node: _Node, raw: RawRx) -> None:
        batch = self._index.get(id(node))
        if batch is None:
            batch = self._index[id(node)] = []
            self.items.append((node, batch))
        batch.append(raw)

    def __bool__(self) -> bool:
        return bool(self.items)


class SimBus:
    """One simulated bus; SimBus.get(name) is the same object for the same name in this
    process."""

    _buses: dict[str, SimBus] = {}
    _registry = threading.Lock()

    @classmethod
    def get(cls, name: str) -> SimBus:
        with cls._registry:
            bus = cls._buses.get(name)
            if bus is None:
                bus = cls._buses[name] = SimBus(name)
            return bus

    @classmethod
    def discard(cls, name: str) -> None:
        """Forget a bus (tests): its nodes are detached, the next get() makes a new one."""
        with cls._registry:
            bus = cls._buses.pop(name, None)
        if bus is not None:
            with bus._cv:
                for node in list(bus._nodes):
                    bus._detach_locked(node)

    def __init__(self, name: str) -> None:
        self.name = name
        self._cv = threading.Condition()
        self._nodes: list[_Node] = []
        self._thread: threading.Thread | None = None
        self._inject = 0
        self._free_at = 0.0
        self._busy = False
        self._idle = True
        self._held = False
        self.present = True        # the simulated adapters (SimBackend) are plugged in
        self.frames = 0            # frames that went out
        self.attempts = 0          # transmission attempts, those that failed too

    # ------------------------------------------------------------------ for tests
    def inject_error(self, count: int = 1) -> None:
        """Destroys the next `count` transmission attempts (a fault on the wires)."""
        with self._cv:
            self._inject += count

    def hold(self, held: bool = True) -> None:
        """Holds the bus (True: no new transmission starts) or lets it go: the frames
        queued meanwhile then compete in one arbitration."""
        with self._cv:
            self._held = held
            self._cv.notify_all()

    def set_present(self, present: bool) -> None:
        """Unplugs (False) or plugs back (True) every SimBackend's adapter on this bus:
        an unplugged one gets AdapterMissing, and opening one fails until it is back."""
        with self._cv:
            self.present = present
            if not present:
                for node in list(self._nodes):
                    callback = node.on_unplug
                    if callback is not None:
                        self._detach_locked(node)
                        callback()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Waits until no node has a frame it can send and nothing is on the wire."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while self._busy or (not self._held and any(n.can_send() for n in self._nodes)):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(min(left, 0.05))
        return True

    @property
    def nodes(self) -> list[str]:
        with self._cv:
            return [n.name for n in self._nodes]

    # ------------------------------------------------------------------ nodes
    def _attach(self, node: _Node) -> None:
        with self._cv:
            self._nodes.append(node)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=f"simbus-{self.name}",
                                                daemon=True)
                self._thread.start()
            self._cv.notify_all()

    def _detach(self, node: _Node) -> None:
        with self._cv:
            self._detach_locked(node)

    def _detach_locked(self, node: _Node) -> None:
        if node in self._nodes:
            self._nodes.remove(node)
        node.online = False
        self._cv.notify_all()

    def _enqueue(self, node: _Node, can_id: int, flags: int, length: int,
                 data: bytes) -> None:
        out = _Out()
        with self._cv:
            if node not in self._nodes:
                raise AdapterMissing(f"The simulated node {node.name!r} is not on bus "
                                     f"{self.name!r}.")
            if node.settings.listen_only or (flags & F_FD and not node.settings.fd):
                node.tx_dropped += 1   # as Linux: dropped without an echo
                return
            flags = node.dlc_flags(flags)
            if node.settings.loopback and node.online and node.state != "bus-off":
                # off the bus: the frame comes back at once, as the echo and as received
                node.tx_frames += 1
                node.rx_frames += 1
                out.put(node, node.raw(can_id, flags, length, data, True))
                out.put(node, node.raw(can_id, flags, length, data, False))
            else:
                if len(node.queue) >= node.queue_depth:
                    raise TxQueueFull(f"The transmit queue of {node.name!r} is full "
                                      f"({node.queue_depth} frames).")
                node.queue.append(_Tx(can_id, flags, length, data))
                self._cv.notify_all()
        self._deliver(out)

    # ------------------------------------------------------------------ the bus thread
    def _run(self) -> None:
        while True:
            out = _Out()
            with self._cv:
                while True:
                    if not self._nodes:
                        self._thread = None
                        return
                    now = time.monotonic()
                    self._restart_due(now, out)
                    candidates = [] if self._held else [n for n in self._nodes if n.can_send()]
                    if candidates or out:
                        break
                    self._idle = True
                    self._cv.wait(self._restart_wait(now))
                if candidates:
                    candidates.sort(key=lambda n: arbitration_key(n.queue[0].can_id,
                                                                  n.queue[0].flags))
                    tx, losers = candidates[0], candidates[1:]
                    frame = tx.queue[0]
                    # it starts when the bus is free, but not before it was queued: a sleep
                    # that overshot (coarse timers) is caught up, frames back to back,
                    # without ever being ahead of real time; after an idle bus, now
                    start = now if self._idle else max(self._free_at, frame.queued_at)
                    self._idle = False
                    end = start + self._duration(tx, frame)
                    self._busy = True
            self._deliver(out)
            if not candidates:
                continue
            delay = end - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            with self._cv:
                out = self._resolve(tx, frame, losers)
                self._free_at = end
                self._busy = False
                self._cv.notify_all()
            self._deliver(out)

    @staticmethod
    def _deliver(out: _Out) -> None:
        for node, batch in out.items:
            node.deliver(batch)

    @staticmethod
    def _duration(tx: _Node, frame: _Tx) -> float:
        nominal, data = frame_bits(frame.can_id, frame.flags, frame.length)
        seconds = nominal / tx.settings.bitrate
        if data:
            seconds += data / tx.settings.data_bitrate
        return seconds

    def _restart_wait(self, now: float) -> float | None:
        due = [n.bus_off_at + n.settings.restart_ms / 1000 for n in self._nodes
               if n.state == "bus-off" and n.settings.restart_ms > 0]
        return max(0.0, min(due) - now) if due else None

    def _restart_due(self, now: float, out: _Out) -> None:
        for node in self._nodes:
            if (node.state == "bus-off" and node.settings.restart_ms > 0
                    and now >= node.bus_off_at + node.settings.restart_ms / 1000):
                self._restart(node, out)

    def _restart(self, node: _Node, out: _Out) -> None:
        node.reset()
        node.restarts += 1
        out.put(node, node.raw(*_error_raw(CAN_ERR_RESTARTED), own=False))
        self._cv.notify_all()

    @staticmethod
    def _compatible(node: _Node, tx: _Node, frame: _Tx) -> bool:
        """Whether `node` takes part in `tx`'s frame without destroying it."""
        if node.settings.bitrate != tx.settings.bitrate:
            return False
        if frame.flags & F_FD:
            if not node.settings.fd:
                return False
            if frame.flags & F_BRS and node.settings.data_bitrate != tx.settings.data_bitrate:
                return False
            if _crc_mismatch(node, tx):
                return False
        return True

    def _resolve(self, tx: _Node, frame: _Tx, losers: list[_Node]) -> _Out:
        out = _Out()
        for node in losers:
            node.arbitration_lost += 1
            if node.settings.one_shot and node.queue and node.online:
                lost = node.queue.popleft()
                out.put(node, node.error(CAN_ERR_LOSTARB))
                out.put(node, node.raw(lost.can_id, lost.flags, lost.length, lost.data, True))
        if not tx.queue or tx.queue[0] is not frame or not tx.listening():
            # flushed, reconfigured or unplugged while it was on the wire: nothing happened
            return out
        self.attempts += 1
        others = [n for n in self._nodes if n is not tx and n.listening()]
        fit = [n for n in others if self._compatible(n, tx, frame)]
        spoilers = [n for n in others if not n.settings.listen_only and n not in fit]
        ackers = [n for n in fit if not n.settings.listen_only]
        if self._inject or spoilers:
            if not spoilers:
                self._inject -= 1
            self._destroyed(tx, frame, others, spoilers, out)
        elif not ackers and not tx.settings.presume_ack:
            self._not_acknowledged(tx, frame, out)
        else:   # (presume-ack: nobody acknowledged it, and that counts as sent)
            tx.queue.popleft()
            tx.tec = max(0, tx.tec - 1)
            tx.tx_frames += 1
            flags = frame.flags
            if flags & F_FD and tx.state == "error-passive":
                flags |= F_ESI
            out.put(tx, tx.raw(frame.can_id, flags, frame.length, frame.data, True))
            for node in fit:
                node.rec = max(0, node.rec - 1)
                node.rx_frames += 1
                out.put(node, node.raw(frame.can_id, node.dlc_flags(flags), frame.length,
                                       frame.data, False))
            self.frames += 1
            for node in [tx, *fit]:
                self._update_state(node, out)
        return out

    def _destroyed(self, tx: _Node, frame: _Tx, others: list[_Node], spoilers: list[_Node],
                   out: _Out) -> None:
        tx.bus_errors += 1
        tx.tec += 8
        if tx.settings.berr_reporting and not tx.settings.one_shot:
            out.put(tx, tx.error(CAN_ERR_PROT | CAN_ERR_BUSERROR,
                                 prot=CAN_ERR_PROT_BIT | CAN_ERR_PROT_TX))
        # a node that takes no CAN FD, at the frame's bit rate, sees the FDF bit recessive
        # where its classic frame has a reserved bit: a form error there (ISO 11898-1)
        fdf_at = (CAN_ERR_PROT_LOC_RES1 if frame.can_id & CAN_EFF_FLAG else
                  CAN_ERR_PROT_LOC_RES0) if frame.flags & F_FD else 0
        for node in others:
            if node.settings.listen_only:
                continue
            node.bus_errors += 1
            node.rec = min(node.rec + 8, 128) if node in spoilers else min(node.rec + 1, 255)
            if node.settings.berr_reporting:
                if frame.flags & F_FD and node.settings.fd and _crc_mismatch(node, tx) and \
                        node.settings.bitrate == tx.settings.bitrate:
                    # the other CRC of an ISO and a non-ISO CAN FD frame
                    prot, loc = CAN_ERR_PROT_UNSPEC, CAN_ERR_PROT_LOC_CRC_SEQ
                else:
                    prot = CAN_ERR_PROT_FORM
                    loc = fdf_at if fdf_at and not node.settings.fd and \
                        node.settings.bitrate == tx.settings.bitrate else 0
                out.put(node, node.error(CAN_ERR_PROT | CAN_ERR_BUSERROR, prot=prot, loc=loc))
            self._update_state(node, out)
        self._failed(tx, frame, out, CAN_ERR_PROT | CAN_ERR_BUSERROR)

    def _not_acknowledged(self, tx: _Node, frame: _Tx, out: _Out) -> None:
        tx.bus_errors += 1
        told = tx.tec < 128   # an error passive transmitter's counter stays (ISO 11898-1), ...
        if told:
            tx.tec += 8
        # ... and it tells no more of the same frame's retries, as a Kvaser Leaf does (a lone
        # node would report thousands a second)
        if told and tx.settings.berr_reporting and not tx.settings.one_shot:
            out.put(tx, tx.error(CAN_ERR_PROT | CAN_ERR_BUSERROR | CAN_ERR_ACK,
                                 loc=CAN_ERR_PROT_LOC_ACK))
        self._failed(tx, frame, out, CAN_ERR_ACK)

    def _failed(self, tx: _Node, frame: _Tx, out: _Out, classes: int) -> None:
        self._update_state(tx, out)
        if tx.settings.one_shot and tx.state != "bus-off":
            # tried once only: the echo comes back right after an error frame (Kvaser)
            tx.queue.popleft()
            out.put(tx, tx.error(classes))
            out.put(tx, tx.raw(frame.can_id, frame.flags, frame.length, frame.data, True))

    def _update_state(self, node: _Node, out: _Out) -> None:
        new = state_of(node.tec, node.rec)
        if new == node.state:
            return
        node.state = new
        if new == "bus-off":
            node.bus_off_at = time.monotonic()
            out.put(node, node.error(CAN_ERR_BUSOFF))
            self._cv.notify_all()   # (the bus thread's restart timer)
            return
        if new == "error-active":
            status = CAN_ERR_CRTL_ACTIVE
        elif new == "error-warning":
            status = CAN_ERR_CRTL_TX_WARNING if node.tec >= 96 else CAN_ERR_CRTL_RX_WARNING
        else:
            status = CAN_ERR_CRTL_TX_PASSIVE if node.tec >= 128 else CAN_ERR_CRTL_RX_PASSIVE
        out.put(node, node.error(CAN_ERR_CRTL, ctrl=status))


def _check_rates(settings: BusSettings) -> None:
    """NotSupported for settings that give no bit rate (a time quantum far too long): the
    bus thread would divide by it."""
    s = resolved(settings)
    if s.bitrate <= 0 or (s.fd and s.data_bitrate <= 0):
        raise NotSupported("These settings give a bit rate of 0 (is the time quantum too "
                           "long?).")


def _crc_mismatch(node: _Node, tx: _Node) -> bool:
    """Whether `node` reads the CRC of `tx`'s CAN FD frames otherwise: one of them is in
    the ISO format, the other in the non-ISO one (fd-non-iso)."""
    return node.settings.fd_non_iso != tx.settings.fd_non_iso


def _error_raw(classes: int) -> tuple[int, int, int, bytes]:
    can_id, data = error_frame(classes)
    return can_id, 0, len(data), data


class SimBackend:
    """A CanBackend whose adapter is one node on the simulated bus named by the bus's
    adapter.channel ("sim" when empty)."""

    confirms_tx = True

    def __init__(self, bus: Any, log: Optional[Callable[[str], None]] = None, *,
                 queue_depth: int = DEFAULT_QUEUE, rx_buffer: int = RX_BUFFER) -> None:
        self.channel = bus.adapter.channel or "sim"
        self.name = bus.name or bus.id
        self.settings = settings_of(bus.bus)
        self.queue_depth = queue_depth
        self.rx_buffer = rx_buffer
        self._log = log or (lambda text: None)
        self._bus: SimBus | None = None
        self._node: _Node | None = None
        self._cv = threading.Condition()
        self._inbox: deque[RawRx] = deque()
        self._dropped = 0
        self._unplugged = False

    @property
    def tx_capacity(self) -> int:
        """The frames its transmit queue holds (the scheduler's bursts stay below)."""
        return self.queue_depth

    # ------------------------------------------------------------------ CanBackend
    def open(self) -> None:
        _check_rates(self.settings)
        bus = SimBus.get(self.channel)
        if not bus.present:
            raise AdapterMissing(f"The simulated adapter on bus {self.channel!r} is unplugged.")
        with self._cv:
            self._inbox.clear()
            self._dropped = 0
            self._unplugged = False
        self._node = _Node(bus, self.name, self.settings, self.queue_depth, self._deliver,
                           on_unplug=self._on_unplug)
        self._bus = bus
        bus._attach(self._node)

    def close(self) -> None:
        if self._bus is not None and self._node is not None:
            self._bus._detach(self._node)
        self._bus = None
        with self._cv:
            self._cv.notify_all()

    def recv(self, timeout: float) -> list[RawRx]:
        deadline = time.monotonic() + timeout
        with self._cv:
            while not self._inbox:
                if self._unplugged:
                    raise AdapterMissing(f"The simulated adapter on bus {self.channel!r} "
                                         "was unplugged.")
                if self._bus is None:
                    raise AdapterMissing("The simulated adapter is closed.")
                left = deadline - time.monotonic()
                if left <= 0:
                    return []
                self._cv.wait(left)
            count = min(len(self._inbox), 256)
            batch = [self._inbox.popleft() for _ in range(count)]
            if self._dropped:
                batch[0] = batch[0]._replace(dropped=self._dropped)
                self._dropped = 0
            return batch

    def send(self, can_id: int, flags: int, length: int, data: bytes) -> None:
        bus, node = self._attached()
        bus._enqueue(node, can_id, flags, length, bytes(data[:length]))

    def link_info(self) -> LinkInfo:
        bus, node = self._bus, self._node
        if bus is None or node is None:
            return LinkInfo(state="stopped", name=self.channel, caps=CAPS,
                            hardware=self._hardware())
        with bus._cv:
            return LinkInfo(
                state=node.state, up=node.online, tec=node.tec, rec=node.rec,
                settings=dataclasses.replace(node.settings), clock=CLOCK_HZ,
                restarts=node.restarts, bus_errors=node.bus_errors,
                arbitration_lost=node.arbitration_lost, caps=CAPS, name=self.channel,
                hardware=self._hardware(),
                detail={"kind": "sim", "queued": len(node.queue),
                        "queue_depth": node.queue_depth, "tx_dropped": node.tx_dropped,
                        "tx_frames": node.tx_frames, "rx_frames": node.rx_frames,
                        "nodes": len(bus._nodes), "ctrlmode_supported": sorted(MODES),
                        "tdc_const": dict(TDC_LIMITS)})

    def apply(self, settings: BusSettings) -> None:
        if settings.bitrate <= 0 and not settings.tq:
            raise NotSupported("A bit rate is needed.")
        if settings.fd and settings.data_bitrate < settings.bitrate and not settings.data_tq:
            raise NotSupported("The CAN FD data bit rate must not be below the bit rate.")
        _check_rates(settings)
        if problem := unsupported(settings, MODES, TDC_LIMITS):
            raise NotSupported(problem)
        self.settings = dataclasses.replace(settings)
        bus, node = self._bus, self._node
        if bus is None or node is None:
            return
        with bus._cv:   # as a real adapter: down, set, up
            node.settings = resolved(settings)
            node.reset()
            bus._cv.notify_all()

    def flush_tx(self) -> None:
        bus, node = self._attached()
        with bus._cv:
            node.tx_dropped += len(node.queue)
            node.queue.clear()
            bus._cv.notify_all()

    def restart(self) -> None:
        bus, node = self._attached()
        out = _Out()
        with bus._cv:
            if node.state != "bus-off":
                raise BackendError(f"The simulated adapter on bus {self.channel!r} is not in "
                                   "bus-off: there is nothing to restart.")
            bus._restart(node, out)
        bus._deliver(out)

    # ------------------------------------------------------------------ inside
    def _attached(self) -> tuple[SimBus, _Node]:
        bus, node = self._bus, self._node
        if bus is None or node is None or self._unplugged:
            raise AdapterMissing(f"The simulated adapter on bus {self.channel!r} is not open.")
        return bus, node

    def _hardware(self) -> str:
        return f"Simulated CAN bus {self.channel!r}"

    def _deliver(self, batch: list[RawRx]) -> None:
        with self._cv:
            room = self.rx_buffer - len(self._inbox)
            if room < len(batch):
                self._dropped += len(batch) - max(room, 0)
                batch = batch[:max(room, 0)]
            self._inbox.extend(batch)
            self._cv.notify_all()

    def _on_unplug(self) -> None:
        with self._cv:
            self._unplugged = True
            self._cv.notify_all()


class SimNode:
    """A scripted node on a SimBus, for tests: send() frames, read what it `received`
    (frames and, with berr_reporting, error frames) and `sent` (its frames that went out),
    answer from `on_frame(node, raw)` (called in the bus thread; it may send()), go off the
    bus and back with set_online()."""

    def __init__(self, bus: SimBus | str, name: str = "peer", bitrate: int = 500000, *,
                 fd: bool = False, data_bitrate: int = 2000000, listen_only: bool = False,
                 one_shot: bool = False, restart_ms: int = 100, berr_reporting: bool = False,
                 queue_depth: int = DEFAULT_QUEUE,
                 on_frame: Optional[Callable[[SimNode, RawRx], None]] = None,
                 **modes: Any) -> None:
        """`modes`: the driver-test modes it runs (fd_non_iso, cc_len8_dlc, loopback,
        presume_ack, triple_sampling: BusSettings' fields)."""
        self.bus = SimBus.get(bus) if isinstance(bus, str) else bus
        self.name = name
        self.received: list[RawRx] = []
        self.sent: list[RawRx] = []
        self.on_frame = on_frame
        self._cv = threading.Condition()
        if unknown := set(modes) - {attr for attr, _mode in TEST_MODES}:
            raise TypeError(f"not a mode of a simulated node: {', '.join(sorted(unknown))}")
        on: dict[str, Any] = {k: bool(v) for k, v in modes.items()}
        settings = BusSettings(bitrate=bitrate, fd=fd, data_bitrate=data_bitrate,
                               listen_only=listen_only, one_shot=one_shot,
                               restart_ms=restart_ms, berr_reporting=berr_reporting, **on)
        self._node = _Node(self.bus, name, settings, queue_depth, self._deliver)
        self.bus._attach(self._node)

    def send(self, can_id: int, data: bytes = b"", *, flags: int = 0,
             length: int | None = None) -> None:
        if length is None:
            length = len(data)
        self.bus._enqueue(self._node, can_id, flags, length, bytes(data[:length]))

    def set_online(self, online: bool) -> None:
        """Off the bus (False: it neither acknowledges nor sends) or back on it."""
        with self.bus._cv:
            self._node.online = online
            if online and self._node not in self.bus._nodes:
                self.bus._attach(self._node)
            self.bus._cv.notify_all()

    def close(self) -> None:
        self.bus._detach(self._node)

    def flush(self) -> None:
        with self.bus._cv:
            self._node.queue.clear()

    @property
    def tec(self) -> int:
        return self._node.tec

    @property
    def rec(self) -> int:
        return self._node.rec

    @property
    def state(self) -> str:
        return self._node.state

    def frames(self) -> list[RawRx]:
        """What it received that is not an error frame."""
        with self._cv:
            return [r for r in self.received if not r.can_id & CAN_ERR_FLAG]

    def wait(self, predicate: Callable[[SimNode], bool], timeout: float = 5.0) -> bool:
        """Waits until predicate(self) is true (checked whenever something arrives)."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while not predicate(self):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(min(left, 0.05))
        return True

    def _deliver(self, batch: Iterable[RawRx]) -> None:
        for raw in batch:
            with self._cv:
                (self.sent if raw.own else self.received).append(raw)
                self._cv.notify_all()
            if self.on_frame is not None and not raw.own:
                self.on_frame(self, raw)
