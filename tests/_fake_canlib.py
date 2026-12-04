"""A stand-in for Kvaser CANlib (canlib32.dll / libcanlib.so) in Python, for the tests of
the python-can backend. It takes the same ctypes arguments as the library, and it follows
the parts of CANlib's behaviour that code relies on, including the two ways CANlib fails
silently:

  * init access: the first handle of a channel opened without canOPEN_NO_INIT_ACCESS gets
    it ("handle" mode), or every handle its thread opens ("thread" mode: which one the
    real library does is one of the things the hardware run settles). canSetBusParams /
    canSetBusParamsFd / canSetBusOutputControl through a handle without it return canOK
    and change nothing (canERR_NO_ACCESS with canIOCTL_SET_REPORT_ACCESS_ERRORS);
  * a handle without init access that puts an idle channel on bus sets the default bit
    rate (125 kbit/s here);
  * local echo: a frame sent through one handle reaches every other handle of the channel
    that is on bus with canIOCTL_SET_LOCAL_TXECHO on (the default), flagged
    canMSG_LOCAL_TXACK when that handle has canIOCTL_SET_LOCAL_TXACK on; the echo comes
    when the frame was acknowledged, which needs a peer (ack=True) and normal mode: a
    frame nobody acknowledges stays queued until canIOCTL_FLUSH_TX_BUFFER;
  * a classic frame keeps its DLC 9..15 only on a handle opened with
    canOPEN_ACCEPT_LARGE_DLC, and only such a handle sends one (canWrite's dlc 9..15 with
    8 data bytes; any other sends DLC 8); time stamps are per handle (0 when it went on
    bus), in its timer scale, as wide as `ulong_bits`; a full receive queue drops frames
    and flags the next one with canMSGERR_SW_OVERRUN;
  * a channel's handles all run one protocol: classic, CAN FD (canOPEN_CAN_FD) or non-ISO
    CAN FD (canOPEN_CAN_FD_NONISO, only on a channel with canCHANNEL_CAP_CAN_FD_NONISO); a
    handle in another mode is refused (canERR_NOT_SUPPORTED). `opens` records every
    canOpenChannel (channel, flags);
  * canSetBusParams' noSamp (1 or 3) is kept and canGetBusParams tells it; a preset bit
    rate samples once. A channel's `triple` says what its device does with 3: "take",
    "ignore" (keeps 1, canOK) or "refuse" (canERR_PARAM);
  * with reuse_handles, a new handle gets the lowest number free, as CANlib's handle table
    gives them: a number closed twice may close somebody else's handle.

For failures: refuse_bitrates (canSetBusParams answers canERR_PARAM for them, as a device
does for a timing it can't run), failing (a function name -> the error code it returns,
doing nothing), before_call (called as before_call(name, args) ahead of every function,
outside the library's lock: a test runs something at an exact point).

`fake.dll` is the library object (fake.dll["canReadWait"](...)); install(module) puts
python-can's wrapped functions (with python-can's error checks) into its kvaser module, so
python-can's own KvaserBus runs on the fake too."""
from __future__ import annotations

import ctypes
import threading
import time
from collections import deque

from ser2netweb.can import kvaser as kv

LEAF_CAPS = (0x1 | 0x2 | 0x4 | 0x40 | 0x80 | kv.canCHANNEL_CAP_CAN_FD
             | kv.canCHANNEL_CAP_CAN_FD_NONISO | kv.canCHANNEL_CAP_SILENT_MODE
             | kv.canCHANNEL_CAP_SINGLE_SHOT)
VIRTUAL_CAPS = 0x1 | 0x2 | 0x4 | kv.canCHANNEL_CAP_VIRTUAL | kv.canCHANNEL_CAP_CAN_FD \
    | kv.canCHANNEL_CAP_SILENT_MODE

CLASSIC_PRESETS = {-1: (1_000_000, 5, 2, 1), -2: (500_000, 13, 2, 1), -3: (250_000, 13, 2, 1),
                   -4: (125_000, 13, 2, 1), -5: (100_000, 13, 2, 1), -6: (62_500, 13, 2, 1),
                   -7: (50_000, 13, 2, 1), -8: (83_333, 13, 2, 1), -9: (10_000, 13, 2, 1)}
FD_PRESETS = {-1000: (500_000, 63, 16, 16), -1001: (1_000_000, 31, 8, 8),
              -1002: (2_000_000, 15, 4, 4), -1003: (4_000_000, 7, 2, 2),
              -1004: (8_000_000, 2, 2, 1)}
DEFAULT_PARAMS = (125_000, 13, 2, 1)

ERROR_TEXT = {0: "No error", -1: "Error in parameter", -2: "No messages available",
              -3: "Specified device not found", -10: "Handle is invalid",
              -13: "Transmit buffer overflow", -19: "Not supported",
              -31: "Access denied", -7: "Timeout occurred"}


def target(arg):
    """The ctypes object a pointer argument points to (byref, pointer, or the object)."""
    if hasattr(arg, "_obj"):
        return arg._obj
    if hasattr(arg, "contents"):
        return arg.contents
    return arg


def put(arg, value):
    target(arg).value = value


def put_bytes(arg, data: bytes, size: int):
    obj = target(arg)
    n = min(len(data), size, ctypes.sizeof(obj))
    ctypes.memmove(ctypes.addressof(obj), data, n)


def value(arg):
    return int(getattr(arg, "value", arg) or 0)


class Channel:
    def __init__(self, index, *, name, device, serial, ean, caps, chan_on_card=0,
                 card_number=0, firmware=(3, 25, 0, 753), driver="kcany",
                 driver_version=(5, 46, 0, 0)):
        self.index = index
        self.name, self.device, self.serial, self.ean = name, device, serial, ean
        self.caps, self.chan_on_card, self.card_number = caps, chan_on_card, card_number
        self.firmware = firmware
        self.driver, self.driver_version = driver, driver_version
        self.handles = []
        self.init_handle = None      # "handle" mode: the handle with init access
        self.init_thread = None      # "thread" mode: the thread whose handles have it
        self.params = DEFAULT_PARAMS
        self.nosamp = 1              # samples per bit (canSetBusParams' noSamp)
        self.triple = "take"         # noSamp 3: "take", "ignore" (keeps 1) or "refuse"
        self.fd_params = (2_000_000, 15, 4, 4)
        self.mode = kv.canDRIVER_NORMAL
        self.fd = None               # open as CAN FD (True), classic (False), not open (None)
        self.non_iso = False         # ... as non-ISO CAN FD
        self.status = kv.canSTAT_ERROR_ACTIVE
        self.tec = self.rec = self.overrun_errors = 0
        self.stats = [0, 0, 0, 0, 0, 0, 0]
        self.tx = deque()            # (sender handle, ident, data, dlc, flags)
        self.ack = True              # another node acknowledges frames
        self.ignore_silent = False   # the device stays in normal mode whatever it is told
        self.leds = []

    def on_bus(self):
        return [h for h in self.handles if h.on_bus]

    def flags(self):
        f = 0
        if self.on_bus():
            f |= kv.canCHANNEL_IS_OPEN
            if self.fd:
                f |= kv.canCHANNEL_IS_CANFD
        if any(h.flags & kv.canOPEN_EXCLUSIVE for h in self.handles):
            f |= kv.canCHANNEL_IS_EXCLUSIVE
        return f


class Handle:
    def __init__(self, hid, channel, flags, thread, external=False):
        self.id, self.channel, self.flags, self.thread = hid, channel, flags, thread
        self.external = external
        self.on_bus = False
        self.since = 0.0             # monotonic time it went on bus
        self.scale_us = 1000         # CANlib's default timer scale
        self.local_txecho = True
        self.local_txack = False
        self.txack = False
        self.report_access = False
        self.rx = deque()
        self.overrun = 0


class FakeCanlib:
    def __init__(self, *, init_access_mode="handle", ulong_bits=8 * ctypes.sizeof(ctypes.c_ulong),
                 rx_capacity=4000, clock_start_us=0, reuse_handles=False):
        self.channels: list[Channel] = []
        self.pending: list[Channel] = []   # plugged in after the start (plug_later)
        self.handles: dict[int, Handle] = {}
        self.next_handle = 0
        self.init_access_mode = init_access_mode
        self.ulong_bits = ulong_bits
        self.rx_capacity = rx_capacity
        self.clock_start_us = clock_start_us   # added to every handle's time
        self.handle_level_status = False       # canReadStatus tells an off-bus handle bus-off
        self.no_large_dlc = False              # canOPEN_ACCEPT_LARGE_DLC is refused
        self.reuse_handles = reuse_handles     # the lowest free number for a new handle
        self.refuse_bitrates: set[int] = set()  # canSetBusParams: canERR_PARAM for these
        self.failing: dict[str, int] = {}      # function name -> the error code it returns
        self.before_call = None                # before_call(name, args), outside the lock
        self.wire = []                         # (ident, data, dlc, flags) acknowledged frames
        self.opens = []                        # (channel, flags) of every canOpenChannel
        self.calls = []                        # (function, handle id or None, thread id)
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.dll = _Dll(self)
        self._installed = None

    # ------------------------------------------------------------ set-up for tests
    def add_leaf(self, serial=12345, **kw):
        n = len(self.channels)
        kw.setdefault("name", f"Kvaser Leaf v3 (channel {n})")
        ch = Channel(n, device="Kvaser Leaf v3", serial=serial,
                     ean=int("7330130014244", 16), caps=LEAF_CAPS, **kw)
        self.channels.append(ch)
        return ch

    def plug_later(self, at: int, serial: int = 67890, **kw):
        """A Leaf plugged in (or attached over USB/IP) after the library started: CANlib
        shows it only after canEnumHardwareEx, at index `at`, the channels from there on
        moving up one (their open handles stay with their devices)."""
        kw.setdefault("name", f"Kvaser Leaf v3 (plugged later, serial {serial})")
        ch = Channel(at, device="Kvaser Leaf v3", serial=serial,
                     ean=int("7330130014244", 16), caps=LEAF_CAPS, **kw)
        self.pending.append(ch)
        return ch

    def add_virtual(self, **kw):
        n = len(self.channels)
        kw.setdefault("name", f"Kvaser Virtual CAN Driver (channel {n})")
        kw.setdefault("chan_on_card", sum(1 for c in self.channels if c.serial == 0))
        ch = Channel(n, device="Kvaser Virtual CAN Driver", serial=0, ean=int("0", 16),
                     caps=VIRTUAL_CAPS, driver="kcanv", **kw)
        self.channels.append(ch)
        return ch

    def external_open(self, index, *, bitrate=None, mode=kv.canDRIVER_NORMAL, fd=False,
                      on_bus=True, init=True):
        """Another program opens the channel (the first one gets init access)."""
        flags = (kv.canOPEN_CAN_FD if fd else 0) | (0 if init else kv.canOPEN_NO_INIT_ACCESS)
        with self.lock:
            hid = self._open(index, flags, thread=-1, external=True)
            if hid < 0:
                raise AssertionError(f"the other program could not open channel {index}: {hid}")
            h = self.handles[hid]
            ch = self.channels[index]
            if bitrate and self._has_init(h):
                ch.params = (bitrate, 13, 2, 1)
            if self._has_init(h):
                ch.mode = mode
            if on_bus:
                self._bus_on(h)
            return h

    def external_send(self, h, ident, data, flags=kv.canMSG_STD):
        with self.lock:
            return self._write(h, ident, bytes(data), len(data), flags)

    def inject(self, index, ident, data=b"", flags=kv.canMSG_STD, dlc=None):
        """A frame from another node on the bus (or an error frame: canMSG_ERROR_FRAME)."""
        with self.lock:
            ch = self.channels[index]
            self._deliver(ch, None, ident, bytes(data), len(data) if dlc is None else dlc, flags)

    def set_state(self, index, *, status=None, tec=None, rec=None):
        with self.lock:
            ch = self.channels[index]
            if status is not None:
                ch.status = status
            if tec is not None:
                ch.tec = tec
            if rec is not None:
                ch.rec = rec

    def handles_of(self, index, external=None):
        with self.lock:
            return [h for h in self.channels[index].handles
                    if external is None or h.external == external]

    # ------------------------------------------------------------ CANlib semantics
    def _has_init(self, h):
        ch = self.channels[h.channel]
        if h.flags & kv.canOPEN_NO_INIT_ACCESS:
            return False
        if self.init_access_mode == "thread":
            return ch.init_thread == h.thread
        return ch.init_handle is h

    def _open(self, index, flags, thread, external=False):
        if not 0 <= index < len(self.channels):
            return kv.canERR_NOTFOUND
        ch = self.channels[index]
        if ch.caps & kv.canCHANNEL_CAP_VIRTUAL and not flags & kv.canOPEN_ACCEPT_VIRTUAL:
            return kv.canERR_NOTFOUND
        if flags & kv.canOPEN_ACCEPT_LARGE_DLC and self.no_large_dlc:
            return kv.canERR_PARAM
        if ch.flags() & kv.canCHANNEL_IS_EXCLUSIVE and not flags & kv.canOPEN_OVERRIDE_EXCLUSIVE:
            return kv.canERR_NOCHANNELS
        fd = bool(flags & (kv.canOPEN_CAN_FD | kv.canOPEN_CAN_FD_NONISO))
        non_iso = bool(flags & kv.canOPEN_CAN_FD_NONISO)
        if fd and not ch.caps & kv.canCHANNEL_CAP_CAN_FD:
            return kv.canERR_NOT_SUPPORTED
        if non_iso and not ch.caps & kv.canCHANNEL_CAP_CAN_FD_NONISO:
            return kv.canERR_NOT_SUPPORTED
        if ch.handles and ch.fd is not None and (ch.fd != fd or ch.non_iso != non_iso):
            return kv.canERR_NOT_SUPPORTED
        if flags & kv.canOPEN_REQUIRE_INIT_ACCESS and (
                ch.init_thread not in (None, thread) if self.init_access_mode == "thread"
                else ch.init_handle is not None):
            return kv.canERR_NO_ACCESS
        if self.reuse_handles:
            hid = min(set(range(len(self.handles) + 1)) - set(self.handles))
        else:
            hid, self.next_handle = self.next_handle, self.next_handle + 1
        h = Handle(hid, index, flags, thread, external)
        self.handles[h.id] = h
        ch.handles.append(h)
        ch.fd, ch.non_iso = fd, non_iso
        if not flags & kv.canOPEN_NO_INIT_ACCESS:
            if self.init_access_mode == "thread":
                if ch.init_thread is None:
                    ch.init_thread = thread
            elif ch.init_handle is None:
                ch.init_handle = h
        return h.id

    def _bus_on(self, h):
        ch = self.channels[h.channel]
        if not ch.on_bus():
            if ch.init_handle is None and ch.init_thread is None:
                ch.params = DEFAULT_PARAMS        # no init access anywhere: the default
            if ch.status & kv.canSTAT_BUS_OFF:
                ch.status, ch.tec, ch.rec = kv.canSTAT_ERROR_ACTIVE, 0, 0
        if not h.on_bus:
            h.on_bus, h.since = True, time.monotonic()
            h.rx.clear()
        self._pump(ch)

    def _bus_off(self, h):
        h.on_bus = False
        ch = self.channels[h.channel]
        ch.tx = deque(f for f in ch.tx if f[0] is not h)

    def _close(self, h):
        self._bus_off(h)
        ch = self.channels[h.channel]
        ch.handles.remove(h)
        del self.handles[h.id]
        if ch.init_handle is h:
            ch.init_handle = None
        if self.init_access_mode == "thread" and not any(
                x.thread == ch.init_thread and not x.flags & kv.canOPEN_NO_INIT_ACCESS
                for x in ch.handles):
            ch.init_thread = None
        if not ch.handles:
            ch.fd, ch.non_iso = None, False

    def ticks(self, h):
        us = self.clock_start_us + int((time.monotonic() - h.since) * 1e6) if h.on_bus else 0
        return (us // h.scale_us) % (1 << self.ulong_bits), us

    def _write(self, h, ident, data, dlc, flags):
        ch = self.channels[h.channel]
        if not h.on_bus:
            return kv.canERR_PARAM   # CANlib: the handle must be on bus
        if flags & kv.canFDMSG_FDF and not ch.fd:
            return kv.canERR_PARAM
        if len(ch.tx) >= 138:
            return kv.canERR_TXBUFOFL
        ch.tx.append((h, ident, data, dlc, flags))
        self._pump(ch)
        return kv.canOK

    def _pump(self, ch):
        """Transmit what the channel can: normal mode, not bus-off, somebody acknowledges."""
        if ch.mode != kv.canDRIVER_NORMAL or ch.status & kv.canSTAT_BUS_OFF or not ch.ack:
            return
        while ch.tx:
            sender, ident, data, dlc, flags = ch.tx.popleft()
            self.wire.append((ident, data, dlc, flags))
            self._deliver(ch, sender, ident, data, dlc, flags)

    def _deliver(self, ch, sender, ident, data, dlc, flags):
        for h in ch.on_bus():
            f = flags & ~(kv.canMSG_TXACK | kv.canMSG_LOCAL_TXACK)
            if h is sender:
                if not h.txack:
                    continue
                f |= kv.canMSG_TXACK
            elif sender is not None:
                if not h.local_txecho:
                    continue
                if h.local_txack:
                    f |= kv.canMSG_LOCAL_TXACK
            d = dlc
            if not f & kv.canFDMSG_FDF and d > 8 and not h.flags & kv.canOPEN_ACCEPT_LARGE_DLC:
                d = 8
            _ticks, us = self.ticks(h)
            if len(h.rx) >= self.rx_capacity:
                h.overrun += 1
                continue
            if h.overrun:
                f |= kv.canMSGERR_SW_OVERRUN
                h.overrun = 0
            h.rx.append((ident, data, d, f, us))
        self.cond.notify_all()

    # ------------------------------------------------------------ the functions
    def call(self, name, args):
        fn = getattr(self, "f_" + name, None)
        if fn is None:
            raise AttributeError(f"function '{name}' not found")
        if self.before_call is not None:
            self.before_call(name, args)
        with self.lock:
            handle = None
            if name not in ("canGetNumberOfChannels", "canGetChannelData", "canOpenChannel",
                            "canEnumHardwareEx", "canGetErrorText", "canGetVersion",
                            "canInitializeLibrary") and args:
                handle = value(args[0])
            self.calls.append((name, handle, threading.get_ident()))
            if name in self.failing:
                return self.failing[name]
        return fn(*args)

    def _h(self, arg):
        return self.handles.get(value(arg))

    def f_canInitializeLibrary(self):
        return None

    def f_canGetVersion(self):
        return 0x0532

    def f_canEnumHardwareEx(self, count):
        """(CANlib 5.x has no canEnumHardware: this is the call.)"""
        for ch in self.pending:
            at = ch.index
            self.channels.insert(at, ch)
            for h in self.handles.values():
                if h.channel >= at:
                    h.channel += 1
            for n, c in enumerate(self.channels):
                c.index = n
        self.pending = []
        put(count, len(self.channels))
        return kv.canOK

    def f_canGetErrorText(self, code, buf, size):
        put_bytes(buf, ERROR_TEXT.get(value(code), "Unknown error").encode() + b"\0",
                  value(size))
        return kv.canOK

    def f_canGetNumberOfChannels(self, count):
        with self.lock:
            put(count, len(self.channels))
        return kv.canOK

    def f_canGetChannelData(self, channel, item, buf, size):
        with self.lock:
            index, item, size = value(channel), value(item), value(size)
            if not 0 <= index < len(self.channels):
                return kv.canERR_NOTFOUND
            ch = self.channels[index]

            def v4(parts):
                return (parts[0] << 48) | (parts[1] << 32) | (parts[2] << 16) | parts[3]
            items = {
                kv.canCHANNELDATA_CHANNEL_CAP: (ch.caps, 4),
                kv.canCHANNELDATA_CHANNEL_FLAGS: (ch.flags(), 4),
                kv.canCHANNELDATA_CARD_NUMBER: (ch.card_number, 4),
                kv.canCHANNELDATA_CHAN_NO_ON_CARD: (ch.chan_on_card, 4),
                kv.canCHANNELDATA_CARD_SERIAL_NO: (ch.serial, 8),
                kv.canCHANNELDATA_CARD_UPC_NO: (ch.ean, 8),
                kv.canCHANNELDATA_CARD_FIRMWARE_REV: (v4(ch.firmware), 8),
                kv.canCHANNELDATA_DRIVER_FILE_VERSION: (v4(ch.driver_version), 8),
            }
            texts = {kv.canCHANNELDATA_CHANNEL_NAME: ch.name,
                     kv.canCHANNELDATA_DEVDESCR_ASCII: ch.device,
                     kv.canCHANNELDATA_DRIVER_NAME: ch.driver}
            if item in items:
                number, width = items[item]
                put_bytes(buf, number.to_bytes(width, "little"), size)
            elif item in texts:
                put_bytes(buf, texts[item].encode("latin-1") + b"\0", size)
            else:
                return kv.canERR_NOT_IMPLEMENTED
        return kv.canOK

    def f_canOpenChannel(self, channel, flags):
        with self.lock:
            self.opens.append((value(channel), value(flags)))
            return self._open(value(channel), value(flags), threading.get_ident())

    def f_canClose(self, hnd):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            self._close(h)
        return kv.canOK

    def f_canBusOn(self, hnd):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            self._bus_on(h)
        return kv.canOK

    def f_canBusOff(self, hnd):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            self._bus_off(h)
        return kv.canOK

    def _setter(self, hnd, apply):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            if not self._has_init(h):
                return kv.canERR_NO_ACCESS if h.report_access else kv.canOK
            return apply(self.channels[h.channel])

    def f_canSetBusParams(self, hnd, freq, tseg1, tseg2, sjw, nosamp, sync):
        def apply(ch):
            f = value(freq)
            samples = value(nosamp) or 1
            if (CLASSIC_PRESETS.get(f) or FD_PRESETS.get(f) or (f,))[0] in self.refuse_bitrates:
                return kv.canERR_PARAM
            if samples not in (1, 3) or (samples == 3 and ch.triple == "refuse"):
                return kv.canERR_PARAM
            if f < 0:
                if f not in CLASSIC_PRESETS and f not in FD_PRESETS:
                    return kv.canERR_PARAM
                ch.params = CLASSIC_PRESETS.get(f) or FD_PRESETS[f]
                ch.nosamp = 1                     # (a preset: CANlib's own timing)
            elif value(tseg1) or value(tseg2):
                ch.params = (f, value(tseg1), value(tseg2), value(sjw) or 1)
                ch.nosamp = 3 if samples == 3 and ch.triple == "take" else 1
            else:
                return kv.canERR_PARAM            # no quanta for a bit rate CANlib has no preset of
            return kv.canOK
        return self._setter(hnd, apply)

    def f_canSetBusParamsC200(self, hnd, btr0, btr1):
        return kv.canERR_NOT_IMPLEMENTED

    def f_canSetBusParamsFd(self, hnd, freq, tseg1, tseg2, sjw):
        def apply(ch):
            f = value(freq)
            if f < 0:
                if f not in FD_PRESETS:
                    return kv.canERR_PARAM
                ch.fd_params = FD_PRESETS[f]
            else:
                ch.fd_params = (f, value(tseg1), value(tseg2), value(sjw) or 1)
            return kv.canOK
        return self._setter(hnd, apply)

    def f_canSetBusOutputControl(self, hnd, mode):
        def apply(ch):
            m = value(mode)
            if not (m == kv.canDRIVER_SILENT and ch.ignore_silent):
                ch.mode = m
            self._pump(ch)
            return kv.canOK
        return self._setter(hnd, apply)

    def f_canGetBusParams(self, hnd, freq, tseg1, tseg2, sjw, nosamp, sync):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            ch = self.channels[h.channel]
            f, t1, t2, s = ch.params
            n = ch.nosamp
            if self.handle_level_status and not h.on_bus:
                f = t1 = t2 = s = 0
            for arg, v in ((freq, f), (tseg1, t1), (tseg2, t2), (sjw, s), (nosamp, n),
                           (sync, 0)):
                put(arg, v)
        return kv.canOK

    def f_canGetBusParamsFd(self, hnd, freq, tseg1, tseg2, sjw):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            for arg, v in zip((freq, tseg1, tseg2, sjw), self.channels[h.channel].fd_params):
                put(arg, v)
        return kv.canOK

    def f_canGetBusOutputControl(self, hnd, mode):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            put(mode, self.channels[h.channel].mode)
        return kv.canOK

    def f_canSetAcceptanceFilter(self, hnd, code, mask, ext):
        return kv.canOK

    def f_canIoCtl(self, hnd, func, buf, size):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            func = value(func)
            if func == kv.canIOCTL_FLUSH_TX_BUFFER:
                ch = self.channels[h.channel]
                ch.tx = deque(f for f in ch.tx if f[0] is not h)
                return kv.canOK
            arg = value(target(buf)) if buf else 0
            if func == kv.canIOCTL_SET_TIMER_SCALE:
                h.scale_us = arg
            elif func == kv.canIOCTL_SET_LOCAL_TXECHO:
                h.local_txecho = bool(arg)
            elif func == kv.canIOCTL_SET_LOCAL_TXACK:
                h.local_txack = bool(arg)
            elif func == kv.canIOCTL_SET_TXACK:
                h.txack = bool(arg)
            elif func == kv.canIOCTL_SET_REPORT_ACCESS_ERRORS:
                h.report_access = bool(arg)
            elif func == kv.canIOCTL_GET_TX_BUFFER_LEVEL:
                put(buf, sum(1 for f in self.channels[h.channel].tx if f[0] is h))
            else:
                return kv.canERR_NOT_IMPLEMENTED
        return kv.canOK

    def f_canWrite(self, hnd, ident, buf, dlc, flags):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            n = value(dlc)
            f = value(flags)
            obj = target(buf)
            if not f & kv.canFDMSG_FDF:
                if n > 15:
                    return kv.canERR_PARAM
                # a classic frame carries 8 bytes at most; a DLC of 9..15 only from a
                # handle opened with canOPEN_ACCEPT_LARGE_DLC (else DLC 8)
                data = bytes(obj)[:min(n, 8)] if obj is not None else b""
                if n > 8 and not h.flags & kv.canOPEN_ACCEPT_LARGE_DLC:
                    n = 8
            else:
                data = bytes(obj)[:n] if obj is not None else b""
            return self._write(h, value(ident), data, n, f)

    def f_canWriteSync(self, hnd, timeout):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            return kv.canERR_TIMEOUT if any(f[0] is h for f in self.channels[h.channel].tx) \
                else kv.canOK

    def f_canReadWait(self, hnd, ident, buf, dlc, flags, stamp, timeout):
        end = time.monotonic() + value(timeout) / 1000.0
        with self.cond:
            while True:
                h = self._h(hnd)
                if h is None:
                    return kv.canERR_INVHANDLE
                if h.rx:
                    break
                left = end - time.monotonic()
                if left <= 0:
                    return kv.canERR_NOMSG
                self.cond.wait(min(left, 0.05))
            i, data, d, f, us = h.rx.popleft()
            put(ident, i)
            put_bytes(buf, data, 64)
            put(dlc, d)
            put(flags, f)
            put(stamp, (us // h.scale_us) % (1 << self.ulong_bits))
        return kv.canOK

    def f_canReadStatus(self, hnd, flags):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            ch = self.channels[h.channel]
            status = ch.status | (kv.canSTAT_TX_PENDING if ch.tx else 0)
            if self.handle_level_status and not h.on_bus:
                status = kv.canSTAT_BUS_OFF
            put(flags, status)
        return kv.canOK

    def f_canRequestChipStatus(self, hnd):
        return kv.canOK if self._h(hnd) else kv.canERR_INVHANDLE

    def f_canReadErrorCounters(self, hnd, tx, rx, ov):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            ch = self.channels[h.channel]
            put(tx, ch.tec)
            put(rx, ch.rec)
            put(ov, ch.overrun_errors)
        return kv.canOK

    def f_canRequestBusStatistics(self, hnd):
        return kv.canOK if self._h(hnd) else kv.canERR_INVHANDLE

    def f_canGetBusStatistics(self, hnd, stats, size):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            obj = target(stats)
            for (field, _type), v in zip(obj._fields_, self.channels[h.channel].stats):
                setattr(obj, field, v)
        return kv.canOK

    def f_kvReadTimer(self, hnd, out):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            put(out, self.ticks(h)[0] % (1 << 32))
        return kv.canOK

    def f_kvFlashLeds(self, hnd, action, timeout):
        with self.lock:
            h = self._h(hnd)
            if h is None:
                return kv.canERR_INVHANDLE
            self.channels[h.channel].leds.append((value(action), value(timeout)))
        return kv.canOK

    # ------------------------------------------------------------ python-can's module
    # python-can's wrappers: which error check each one has (canlib.py)
    INIT_CHECK = ("canGetNumberOfChannels", "kvReadTimer", "canBusOn", "canSetBusParams",
                  "canSetBusParamsC200", "canSetBusParamsFd", "canSetBusOutputControl",
                  "canGetChannelData")
    OPERATION_CHECK = ("canGetErrorText", "canBusOff", "canClose", "canSetAcceptanceFilter",
                       "canWrite", "canWriteSync", "canIoCtl", "canGetVersion", "kvFlashLeds",
                       "canRequestBusStatistics", "canGetBusStatistics")

    def install(self, module):
        """Puts the fake into python-can's kvaser module (as if CANlib had loaded)."""
        saved = {name: module.__dict__.get(name, _MISSING) for name in
                 (*self.INIT_CHECK, *self.OPERATION_CHECK, "canReadWait", "canOpenChannel",
                  "canIoCtlInit", "canInitializeLibrary", "__canlib")}
        self._installed = (module, saved)

        def wrap(name, kind):
            fname = "canIoCtl" if name == "canIoCtlInit" else name

            def fn(*args):
                result = self.call(fname, args)
                code = int(result or 0)
                if kind == "handle":
                    if code < 0:
                        raise module.CANLIBInitializationError(fn, code, args)
                    return module.c_canHandle(code)
                if code < 0 and not (kind == "read" and code == kv.canERR_NOMSG):
                    cls = (module.CANLIBInitializationError if kind == "init"
                           else module.CANLIBOperationError)
                    raise cls(fn, code, args)
                return code
            fn.__name__ = name
            return fn
        for name in self.INIT_CHECK:
            setattr(module, name, wrap(name, "init"))
        for name in self.OPERATION_CHECK:
            setattr(module, name, wrap(name, "operation"))
        module.canIoCtlInit = wrap("canIoCtlInit", "init")
        module.canReadWait = wrap("canReadWait", "read")
        module.canOpenChannel = wrap("canOpenChannel", "handle")
        module.canInitializeLibrary = lambda: None
        setattr(module, "__canlib", self.dll)

    def uninstall(self):
        if self._installed is None:
            return
        module, saved = self._installed
        for name, v in saved.items():
            if v is _MISSING:
                module.__dict__.pop(name, None)
            else:
                setattr(module, name, v)
        self._installed = None


_MISSING = object()


class _Fn:
    def __init__(self, fake, name):
        self.fake, self.name = fake, name
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.fake.call(self.name, args)


class _Dll:
    """fake.dll: what ctypes.WinDLL("canlib32") is to the code under test."""

    def __init__(self, fake):
        self._fake = fake

    def __getitem__(self, name):
        if not hasattr(self._fake, "f_" + name):
            raise AttributeError(f"function '{name}' not found")
        return _Fn(self._fake, name)
