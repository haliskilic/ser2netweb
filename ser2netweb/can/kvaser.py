"""The calls into Kvaser CANlib (canlib32.dll on Windows, libcanlib.so of Kvaser's linuxcan)
that the python-can backend makes itself, next to the ones python-can's own `kvaser`
interface makes: status, error counters, bus statistics, the settings a channel really
runs, channel data, and reading frames with all of CANlib's flags.

Facts of CANlib this code is built on (canlib.h; the hardware-dependent ones are checked
on the device, see the CAN backend's notes):
  * a handle is meant for the thread that opened it, so every thread that asks for status
    opens its own handle, without init access (canOPEN_NO_INIT_ACCESS). (python-can's
    KvaserBus opens its read and write handles in one thread and is used from others: the
    reader reads the read handle, the sender writes the write handle; as python-can does);
  * only one handle of a channel has "init access" (bit rate, driver mode). A call to set
    those through any other handle returns canOK and does nothing, unless the handle has
    canIOCTL_SET_REPORT_ACCESS_ERRORS on: what a channel runs is read back, never assumed;
  * a frame another handle of the same channel sent (another program on this computer,
    or the other handle of the same python-can bus) comes in with canMSG_LOCAL_TXACK;
  * a classic frame keeps a DLC of 9..15 only on a handle opened with
    canOPEN_ACCEPT_LARGE_DLC (else CANlib reports DLC 8), and only such a handle sends one
    (canWrite's dlc 9..15 with 8 data bytes; else it goes out as DLC 8);
  * every handle of a channel runs the channel's protocol: CANlib opens no handle in
    another mode (classic, CAN FD with canOPEN_CAN_FD, non-ISO CAN FD with
    canOPEN_CAN_FD_NONISO) than the handles open already, so the mode a handle was opened
    in is the channel's; CANlib has no call that reads it back (non-ISO against ISO is not
    checked on a device yet);
  * canSetBusParams takes the number of samples per bit (noSamp: 1, or 3 for triple
    sampling on classic CAN), and canGetBusParams tells it back; CANlib has no loopback
    or presume-ack setting and no transmitter delay compensation values (a CAN FD
    adapter compensates the delay itself).

Nothing here loads the library: it works on the library object python-can loaded (or a
stand-in object in the tests)."""
from __future__ import annotations

import ctypes
from typing import Any, NamedTuple

from .backend import BackendError

# status codes (canstat.h)
canOK = 0
canERR_PARAM = -1
canERR_NOMSG = -2
canERR_NOTFOUND = -3
canERR_NOMEM = -4
canERR_NOCHANNELS = -5
canERR_TIMEOUT = -7
canERR_NOTINITIALIZED = -8
canERR_NOHANDLES = -9
canERR_INVHANDLE = -10
canERR_DRIVER = -12
canERR_TXBUFOFL = -13
canERR_HARDWARE = -15
canERR_DYNALOAD = -16
canERR_NOT_SUPPORTED = -19
canERR_DRIVERLOAD = -23
canERR_DRIVERFAILED = -24
canERR_NOCARD = -26
canERR_NO_ACCESS = -31
canERR_NOT_IMPLEMENTED = -32

ERROR_NAMES = {
    canERR_PARAM: "canERR_PARAM", canERR_NOMSG: "canERR_NOMSG", canERR_NOTFOUND: "canERR_NOTFOUND",
    canERR_NOMEM: "canERR_NOMEM", canERR_NOCHANNELS: "canERR_NOCHANNELS",
    canERR_TIMEOUT: "canERR_TIMEOUT", canERR_NOTINITIALIZED: "canERR_NOTINITIALIZED",
    canERR_NOHANDLES: "canERR_NOHANDLES", canERR_INVHANDLE: "canERR_INVHANDLE",
    canERR_DRIVER: "canERR_DRIVER", canERR_TXBUFOFL: "canERR_TXBUFOFL",
    canERR_HARDWARE: "canERR_HARDWARE", canERR_DYNALOAD: "canERR_DYNALOAD",
    canERR_NOT_SUPPORTED: "canERR_NOT_SUPPORTED", canERR_DRIVERLOAD: "canERR_DRIVERLOAD",
    canERR_DRIVERFAILED: "canERR_DRIVERFAILED", canERR_NOCARD: "canERR_NOCARD",
    canERR_NO_ACCESS: "canERR_NO_ACCESS", canERR_NOT_IMPLEMENTED: "canERR_NOT_IMPLEMENTED",
}
# the codes that mean the adapter is not there (unplugged, its driver gone)
GONE = frozenset((canERR_NOTFOUND, canERR_NOCHANNELS, canERR_INVHANDLE, canERR_HARDWARE,
                  canERR_DRIVER, canERR_NOCARD, canERR_DRIVERFAILED))

# message flags (canReadWait / canWrite)
canMSG_RTR = 0x0001
canMSG_STD = 0x0002
canMSG_EXT = 0x0004
canMSG_WAKEUP = 0x0008
canMSG_NERR = 0x0010
canMSG_ERROR_FRAME = 0x0020
canMSG_TXACK = 0x0040
canMSG_TXRQ = 0x0080
canMSGERR_HW_OVERRUN = 0x0200
canMSGERR_SW_OVERRUN = 0x0400
canMSGERR_STUFF = 0x0800
canMSGERR_FORM = 0x1000
canMSGERR_CRC = 0x2000
canMSGERR_BIT0 = 0x4000   # sent dominant, read recessive
canMSGERR_BIT1 = 0x8000   # sent recessive, read dominant
canMSGERR_OVERRUN = canMSGERR_HW_OVERRUN | canMSGERR_SW_OVERRUN
canFDMSG_FDF = 0x010000
canFDMSG_BRS = 0x020000
canFDMSG_ESI = 0x040000
canMSG_SINGLE_SHOT = 0x01000000
canMSG_TXNACK = 0x02000000
canMSG_ABL = 0x04000000
canMSG_LOCAL_TXACK = 0x10000000

# canOpenChannel flags
canOPEN_EXCLUSIVE = 0x0008
canOPEN_REQUIRE_EXTENDED = 0x0010
canOPEN_ACCEPT_VIRTUAL = 0x0020
canOPEN_OVERRIDE_EXCLUSIVE = 0x0040
canOPEN_REQUIRE_INIT_ACCESS = 0x0080
canOPEN_NO_INIT_ACCESS = 0x0100
canOPEN_ACCEPT_LARGE_DLC = 0x0200
canOPEN_CAN_FD = 0x0400
canOPEN_CAN_FD_NONISO = 0x0800

# driver modes (canSetBusOutputControl / canGetBusOutputControl)
canDRIVER_OFF = 0
canDRIVER_SILENT = 1
canDRIVER_NORMAL = 4
canDRIVER_SELFRECEPTION = 8
DRIVER_NAMES = {canDRIVER_OFF: "off", canDRIVER_SILENT: "silent", canDRIVER_NORMAL: "normal",
                canDRIVER_SELFRECEPTION: "self-reception"}

# canReadStatus flags
canSTAT_ERROR_PASSIVE = 0x0001
canSTAT_BUS_OFF = 0x0002
canSTAT_ERROR_WARNING = 0x0004
canSTAT_ERROR_ACTIVE = 0x0008
canSTAT_TX_PENDING = 0x0010
canSTAT_RX_PENDING = 0x0020
canSTAT_TXERR = 0x0080
canSTAT_RXERR = 0x0100
canSTAT_HW_OVERRUN = 0x0200
canSTAT_SW_OVERRUN = 0x0400

# canIoCtl functions
canIOCTL_CLEAR_ERROR_COUNTERS = 5
canIOCTL_SET_TIMER_SCALE = 6
canIOCTL_SET_TXACK = 7
canIOCTL_GET_RX_BUFFER_LEVEL = 8
canIOCTL_GET_TX_BUFFER_LEVEL = 9
canIOCTL_FLUSH_RX_BUFFER = 10
canIOCTL_FLUSH_TX_BUFFER = 11
canIOCTL_SET_REPORT_ACCESS_ERRORS = 20
canIOCTL_SET_LOCAL_TXECHO = 32
canIOCTL_SET_LOCAL_TXACK = 46

# canGetChannelData items
canCHANNELDATA_CHANNEL_CAP = 1
canCHANNELDATA_TRANS_CAP = 2
canCHANNELDATA_CHANNEL_FLAGS = 3
canCHANNELDATA_CARD_TYPE = 4
canCHANNELDATA_CARD_NUMBER = 5
canCHANNELDATA_CHAN_NO_ON_CARD = 6
canCHANNELDATA_CARD_SERIAL_NO = 7
canCHANNELDATA_CARD_FIRMWARE_REV = 9
canCHANNELDATA_CARD_HARDWARE_REV = 10
canCHANNELDATA_CARD_UPC_NO = 11
canCHANNELDATA_CHANNEL_NAME = 13
canCHANNELDATA_DLL_FILE_VERSION = 14
canCHANNELDATA_DRIVER_FILE_VERSION = 21
canCHANNELDATA_DEVDESCR_ASCII = 26
canCHANNELDATA_DRIVER_NAME = 27

# canCHANNELDATA_CHANNEL_FLAGS
canCHANNEL_IS_EXCLUSIVE = 0x0001
canCHANNEL_IS_OPEN = 0x0002       # another handle has the channel on bus
canCHANNEL_IS_CANFD = 0x0004      # the channel is open as CAN FD

# canCHANNELDATA_CHANNEL_CAP
CAP_NAMES = (
    (0x00000001, "extended"), (0x00000002, "bus-statistics"), (0x00000004, "error-counters"),
    (0x00000008, "can-diagnostics"), (0x00000010, "generate-error"),
    (0x00000020, "generate-overload"), (0x00000040, "tx-request"),
    (0x00000080, "tx-acknowledge"), (0x00010000, "virtual"), (0x00020000, "simulated"),
    (0x00040000, "remote"), (0x00080000, "can-fd"), (0x00100000, "can-fd-non-iso"),
    (0x00200000, "silent-mode"), (0x00400000, "single-shot"), (0x00800000, "logger"),
    (0x01000000, "remote-access"), (0x02000000, "script"), (0x04000000, "lin-hybrid"),
    (0x08000000, "io-api"), (0x10000000, "cantegrity"),
)
canCHANNEL_CAP_BUS_STATISTICS = 0x00000002
canCHANNEL_CAP_ERROR_COUNTERS = 0x00000004
canCHANNEL_CAP_VIRTUAL = 0x00010000
canCHANNEL_CAP_SIMULATED = 0x00020000
canCHANNEL_CAP_CAN_FD = 0x00080000
canCHANNEL_CAP_CAN_FD_NONISO = 0x00100000
canCHANNEL_CAP_SILENT_MODE = 0x00200000
canCHANNEL_CAP_SINGLE_SHOT = 0x00400000

kvLED_ACTION_ALL_LEDS_ON = 0
kvLED_ACTION_ALL_LEDS_OFF = 1

# python-can sets this timer scale (µs per tick) on the handles it opens
PYTHONCAN_TICK_US = 10


class CanlibError(BackendError):
    """A CANlib call that failed; `code` is its canERR_* status."""

    def __init__(self, function: str, code: int, text: str = "") -> None:
        name = ERROR_NAMES.get(code, str(code))
        super().__init__(f"CANlib {function} failed: {text or name}"
                         + (f" ({name})" if text and name not in text else "") + ".")
        self.function = function
        self.code = code


class BusStatistics(ctypes.Structure):
    """canBusStatistics (canlib.h); unsigned long is 4 bytes on Windows, 8 on Linux."""
    _fields_ = [("std_data", ctypes.c_ulong), ("std_remote", ctypes.c_ulong),
                ("ext_data", ctypes.c_ulong), ("ext_remote", ctypes.c_ulong),
                ("err_frame", ctypes.c_ulong), ("bus_load", ctypes.c_ulong),
                ("overruns", ctypes.c_ulong)]


class BusParams(NamedTuple):
    freq: int       # bit/s
    tseg1: int      # time quanta after the sync segment up to the sample point
    tseg2: int      # time quanta after the sample point
    sjw: int
    nosamp: int = 1

    @property
    def sample_point(self) -> float:
        quanta = 1 + self.tseg1 + self.tseg2
        return round((1 + self.tseg1) / quanta, 4) if self.tseg1 + self.tseg2 else 0.0


class RawMessage(NamedTuple):
    ident: int
    data: bytes     # min(dlc, 64) bytes of the buffer
    dlc: int        # as CANlib reports it: bytes for CAN FD, the DLC (up to 15) for classic
    flags: int
    time: int       # in the handle's timer scale, as wide as the C `unsigned long`


class ChannelInfo(NamedTuple):
    channel: int
    name: str           # canCHANNELDATA_CHANNEL_NAME: "Kvaser Leaf v3 (channel 0)"
    device: str         # canCHANNELDATA_DEVDESCR_ASCII: "Kvaser Leaf v3"
    serial: int
    ean: str            # "73-30130-01424-4"
    card_number: int
    chan_on_card: int   # 0-based
    caps: int
    flags: int          # canCHANNELDATA_CHANNEL_FLAGS when it was read
    firmware: str
    driver: str
    driver_version: str

    @property
    def virtual(self) -> bool:
        return bool(self.caps & (canCHANNEL_CAP_VIRTUAL | canCHANNEL_CAP_SIMULATED))

    @property
    def cap_names(self) -> list[str]:
        return [name for bit, name in CAP_NAMES if self.caps & bit]

    def describe(self) -> str:
        """"Kvaser Leaf v3, serial 12345, EAN 73-30130-01424-4, firmware 3.25.0.753"."""
        parts = [self.device or self.name or f"Kvaser channel {self.channel}"]
        if self.virtual:
            parts.append("virtual channel")
        if self.serial:
            parts.append(f"serial {self.serial}")
        if self.ean:
            parts.append(f"EAN {self.ean}")
        if self.firmware:
            parts.append(f"firmware {self.firmware}")
        return ", ".join(parts)


def version4(value: int) -> str:
    """A CANlib 64-bit version: four 16-bit words, the most significant first."""
    if not value:
        return ""
    return ".".join(str((value >> s) & 0xFFFF) for s in (48, 32, 16, 0))


def decode_ean(raw: bytes) -> str:
    """canCHANNELDATA_CARD_UPC_NO: the EAN as a BCD number in a little-endian 64-bit word
    (the hexadecimal digits read as the EAN's decimal digits), written as Kvaser does:
    73-30130-01424-4. Anything else comes back as hex."""
    value = int.from_bytes(raw[:8], "little")
    if not value:
        return ""
    digits = f"{value:x}"
    if not digits.isdigit():
        return raw[:8].hex()
    if len(digits) == 13:
        return f"{digits[:2]}-{digits[2:7]}-{digits[7:12]}-{digits[12]}"
    return digits


def state_of(status: int) -> str:
    """LinkInfo.state from canReadStatus flags."""
    if status & canSTAT_BUS_OFF:
        return "bus-off"
    if status & canSTAT_ERROR_PASSIVE:
        return "error-passive"
    if status & canSTAT_ERROR_WARNING:
        return "error-warning"
    if status & canSTAT_ERROR_ACTIVE:
        return "error-active"
    return "unknown"


def handle_value(handle: Any) -> int:
    """A handle python-can keeps (c_canHandle, a ctypes c_int) or a plain int, as int."""
    return int(getattr(handle, "value", handle))


class Canlib:
    """Typed calls of the library object `dll` (ctypes; or a stand-in that takes the same
    ctypes arguments). Each function pointer is fetched with dll[name], a new object every
    time, so setting its argument types never changes the ones python-can set on its own
    (dll.name is a cached attribute shared with python-can)."""

    _SIGNATURES: dict[str, tuple[list[Any], Any]] = {
        "canGetNumberOfChannels": ([ctypes.POINTER(ctypes.c_int)], ctypes.c_int),
        "canGetChannelData": ([ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t],
                              ctypes.c_int),
        "canEnumHardware": ([], ctypes.c_int),
        "canEnumHardwareEx": ([ctypes.POINTER(ctypes.c_int)], ctypes.c_int),
        "canOpenChannel": ([ctypes.c_int, ctypes.c_int], ctypes.c_int),
        "canClose": ([ctypes.c_int], ctypes.c_int),
        "canBusOn": ([ctypes.c_int], ctypes.c_int),
        "canBusOff": ([ctypes.c_int], ctypes.c_int),
        "canWriteSync": ([ctypes.c_int, ctypes.c_ulong], ctypes.c_int),
        "canReadWait": ([ctypes.c_int, ctypes.POINTER(ctypes.c_long), ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint),
                         ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong], ctypes.c_int),
        "canReadStatus": ([ctypes.c_int, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_int),
        "canRequestChipStatus": ([ctypes.c_int], ctypes.c_int),
        "canReadErrorCounters": ([ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
                                  ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)],
                                 ctypes.c_int),
        "canGetBusParams": ([ctypes.c_int, ctypes.POINTER(ctypes.c_long)]
                            + [ctypes.POINTER(ctypes.c_uint)] * 5, ctypes.c_int),
        "canGetBusParamsFd": ([ctypes.c_int, ctypes.POINTER(ctypes.c_long)]
                              + [ctypes.POINTER(ctypes.c_uint)] * 3, ctypes.c_int),
        "canGetBusOutputControl": ([ctypes.c_int, ctypes.POINTER(ctypes.c_uint)], ctypes.c_int),
        "canRequestBusStatistics": ([ctypes.c_int], ctypes.c_int),
        "canGetBusStatistics": ([ctypes.c_int, ctypes.POINTER(BusStatistics), ctypes.c_size_t],
                                ctypes.c_int),
        "canIoCtl": ([ctypes.c_int, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint], ctypes.c_int),
        "kvReadTimer": ([ctypes.c_int, ctypes.POINTER(ctypes.c_uint)], ctypes.c_int),
        "kvFlashLeds": ([ctypes.c_int, ctypes.c_int, ctypes.c_int], ctypes.c_int),
        "canGetErrorText": ([ctypes.c_int, ctypes.c_char_p, ctypes.c_uint], ctypes.c_int),
    }

    def __init__(self, dll: Any) -> None:
        self.dll = dll
        self._fns: dict[str, Any] = {}

    def _fn(self, name: str) -> Any:
        fn = self._fns.get(name)
        if fn is None:
            try:
                fn = self.dll[name]
            except (AttributeError, KeyError, TypeError) as e:
                raise CanlibError(name, canERR_NOT_IMPLEMENTED,
                                  "this CANlib has no such function") from e
            argtypes, restype = self._SIGNATURES[name]
            try:
                fn.argtypes = argtypes
                fn.restype = restype
            except AttributeError:
                pass
            self._fns[name] = fn
        return fn

    def call(self, name: str, *args: Any) -> int:
        """The status code of a call; never raises for a CANlib error code."""
        result = self._fn(name)(*args)
        return int(getattr(result, "value", result))

    def check(self, name: str, *args: Any) -> int:
        """Like call(), but a negative status raises CanlibError."""
        status = self.call(name, *args)
        if status < 0:
            raise CanlibError(name, status, self.error_text(status))
        return status

    def error_text(self, code: int) -> str:
        buf = ctypes.create_string_buffer(128)
        try:
            if self.call("canGetErrorText", code, buf, ctypes.sizeof(buf)) < 0:
                return ""
        except (CanlibError, OSError):
            return ""
        return buf.value.decode("ascii", "replace")

    # ---------------------------------------------------------------- channels
    def channel_count(self) -> int:
        n = ctypes.c_int(0)
        self.check("canGetNumberOfChannels", ctypes.byref(n))
        return int(n.value)

    def enum_hardware(self) -> bool:
        """Has CANlib look for adapters plugged in (or out) since it started; False when
        this CANlib can't."""
        n = ctypes.c_int(0)
        try:   # (CANlib 5.x exports only canEnumHardwareEx; it works with handles open)
            return self.call("canEnumHardwareEx", ctypes.byref(n)) >= 0
        except CanlibError:
            pass
        try:
            return self.call("canEnumHardware") >= 0
        except CanlibError:
            return False

    def channel_bytes(self, channel: int, item: int, size: int) -> bytes:
        buf = (ctypes.c_ubyte * size)()
        self.check("canGetChannelData", channel, item, ctypes.byref(buf), size)
        return bytes(buf)

    def channel_int(self, channel: int, item: int, size: int = 4) -> int:
        return int.from_bytes(self.channel_bytes(channel, item, size), "little")

    def channel_text(self, channel: int, item: int) -> str:
        return self.channel_bytes(channel, item, 256).split(b"\0")[0].decode("latin-1")

    def channel_info(self, channel: int) -> ChannelInfo:
        """What CANlib says about a channel; an item it does not have is left empty."""
        def get(fn: Any, *args: Any, default: Any) -> Any:
            try:
                return fn(channel, *args)
            except CanlibError:
                return default
        return ChannelInfo(
            channel=channel,
            name=get(self.channel_text, canCHANNELDATA_CHANNEL_NAME, default=""),
            device=get(self.channel_text, canCHANNELDATA_DEVDESCR_ASCII, default=""),
            serial=get(self.channel_int, canCHANNELDATA_CARD_SERIAL_NO, 8, default=0),
            ean=decode_ean(get(self.channel_bytes, canCHANNELDATA_CARD_UPC_NO, 8, default=b"")),
            card_number=get(self.channel_int, canCHANNELDATA_CARD_NUMBER, default=0),
            chan_on_card=get(self.channel_int, canCHANNELDATA_CHAN_NO_ON_CARD, default=0),
            caps=get(self.channel_int, canCHANNELDATA_CHANNEL_CAP, default=0),
            flags=get(self.channel_int, canCHANNELDATA_CHANNEL_FLAGS, default=0),
            firmware=version4(get(self.channel_int, canCHANNELDATA_CARD_FIRMWARE_REV, 8,
                                  default=0)),
            driver=get(self.channel_text, canCHANNELDATA_DRIVER_NAME, default=""),
            driver_version=version4(get(self.channel_int, canCHANNELDATA_DRIVER_FILE_VERSION, 8,
                                        default=0)),
        )

    # ---------------------------------------------------------------- handles
    def open_channel(self, channel: int, flags: int) -> int:
        handle = self.call("canOpenChannel", channel, flags)
        if handle < 0:
            raise CanlibError("canOpenChannel", handle, self.error_text(handle))
        return handle

    def close(self, handle: Any) -> None:
        self.call("canClose", handle_value(handle))

    def bus_on(self, handle: Any) -> None:
        self.check("canBusOn", handle_value(handle))

    def bus_off(self, handle: Any) -> None:
        self.check("canBusOff", handle_value(handle))

    def write_sync(self, handle: Any, timeout_ms: int) -> bool:
        """Waits up to timeout_ms for the handle's queued frames to go out; False when
        some are still queued (or the call failed)."""
        return self.call("canWriteSync", handle_value(handle), max(0, int(timeout_ms))) >= 0

    def ioctl_uint(self, handle: Any, func: int, value: int) -> None:
        buf = ctypes.c_uint(value)
        self.check("canIoCtl", handle_value(handle), func, ctypes.byref(buf), 4)

    def read(self, handle: Any, timeout_ms: int, ident: Any, buf: Any, dlc: Any, flags: Any,
             time: Any) -> bool:
        """One frame into the ctypes buffers given (the reader keeps them); False when
        none came within the timeout. Raises CanlibError for anything else."""
        status = self.call("canReadWait", handle_value(handle), ctypes.byref(ident),
                           ctypes.byref(buf), ctypes.byref(dlc), ctypes.byref(flags),
                           ctypes.byref(time), max(0, int(timeout_ms)))
        if status == canERR_NOMSG or status == canERR_TIMEOUT:
            return False
        if status < 0:
            raise CanlibError("canReadWait", status, self.error_text(status))
        return True

    def read_status(self, handle: Any) -> int:
        flags = ctypes.c_ulong(0)
        self.check("canReadStatus", handle_value(handle), ctypes.byref(flags))
        return int(flags.value)

    def request_chip_status(self, handle: Any) -> None:
        self.check("canRequestChipStatus", handle_value(handle))

    def error_counters(self, handle: Any) -> tuple[int, int, int]:
        tx, rx, ov = ctypes.c_uint(0), ctypes.c_uint(0), ctypes.c_uint(0)
        self.check("canReadErrorCounters", handle_value(handle), ctypes.byref(tx),
                   ctypes.byref(rx), ctypes.byref(ov))
        return int(tx.value), int(rx.value), int(ov.value)

    def bus_params(self, handle: Any) -> BusParams:
        freq = ctypes.c_long(0)
        t1, t2, sjw, nosamp, sync = (ctypes.c_uint(0) for _ in range(5))
        self.check("canGetBusParams", handle_value(handle), ctypes.byref(freq), ctypes.byref(t1),
                   ctypes.byref(t2), ctypes.byref(sjw), ctypes.byref(nosamp), ctypes.byref(sync))
        return BusParams(int(freq.value), int(t1.value), int(t2.value), int(sjw.value),
                         int(nosamp.value))

    def bus_params_fd(self, handle: Any) -> BusParams:
        freq = ctypes.c_long(0)
        t1, t2, sjw = ctypes.c_uint(0), ctypes.c_uint(0), ctypes.c_uint(0)
        self.check("canGetBusParamsFd", handle_value(handle), ctypes.byref(freq),
                   ctypes.byref(t1), ctypes.byref(t2), ctypes.byref(sjw))
        return BusParams(int(freq.value), int(t1.value), int(t2.value), int(sjw.value))

    def driver_mode(self, handle: Any) -> int:
        mode = ctypes.c_uint(0)
        self.check("canGetBusOutputControl", handle_value(handle), ctypes.byref(mode))
        return int(mode.value)

    def bus_statistics(self, handle: Any) -> BusStatistics:
        """The figures of the previous request (they come in later), then a new request."""
        stats = BusStatistics()
        self.check("canGetBusStatistics", handle_value(handle), ctypes.byref(stats),
                   ctypes.sizeof(stats))
        self.check("canRequestBusStatistics", handle_value(handle))
        return stats

    def read_timer(self, handle: Any) -> int:
        """The device's clock in the handle's timer scale (32 bits)."""
        value = ctypes.c_uint(0)
        self.check("kvReadTimer", handle_value(handle), ctypes.byref(value))
        return int(value.value)

    def flash_leds(self, handle: Any, ms: int, action: int = kvLED_ACTION_ALL_LEDS_ON) -> None:
        self.check("kvFlashLeds", handle_value(handle), int(action), int(ms))


ULONG_BITS = 8 * ctypes.sizeof(ctypes.c_ulong)   # canReadWait's time stamp: 32 bits on Windows
