"""The python-can interface "ser2netweb": a CAN bus of a ser2netweb server as a python-can
bus, so every tool that takes its bus from python-can works with it.

    bus = can.Bus(interface="ser2netweb", channel="lab-can",
                  url="https://lab-pc:8080", token="s2n_...")

or through python-can's configuration (~/can.conf, can.ini, CAN_CONFIG), a context:

    [lab]
    interface = ser2netweb
    channel = lab-can
    url = https://lab-pc:8080
    token = s2n_...

URL and token may also come from SER2NETWEB_URL / SER2NETWEB_TOKEN or the
ser2netweb-can.ini file (see ser2netweb_can.config). Registered through the entry point
group can.interface (python-can 4.3 or later).

How python-can's model maps onto a shared remote bus:
  * filters (can_filters) are applied by the server, so only matching frames travel;
  * receive_own_messages: the echoes of this bus object's frames come back (is_rx False);
  * error frames come as python-can error frames (receive_error_frames=False: none);
  * send_periodic without a modifier_callback becomes a periodic job of the server (exact
    timing next to the adapter); with one, python-can's own thread sends;
  * `state` reads the bus: PASSIVE when the adapter only listens, ERROR when it is bus-off,
    stopped or missing, else ACTIVE. It never means "error passive"; `link_state` has the
    controller's real state ("error-active", "error-warning", "error-passive", "bus-off").
    Setting `state` is refused: the bus is shared, its mode is changed with `ser2netweb-can
    set` or settings (below);
  * bitrate, fd, data_bitrate, timing, listen_only (or state=PASSIVE/ACTIVE) are applied to
    the server's bus only when given and different from what the bus runs, and only when
    the token's user may change it (otherwise the bus does not open, with the reason);
    apply_settings=False never changes the bus, a difference is only logged;
  * timestamps are epoch seconds on this computer's clock: the server's stamps (taken at
    the adapter) moved by the measured offset between the two clocks;
  * a classic Message of 8 data bytes with a dlc of 9..15 is a frame that carries that DLC
    (cc-len8-dlc), both ways: received as such, and sent as such where the bus runs
    cc-len8-dlc (else refused, raw-dlc-off); `protocol` is CAN_FD_NON_ISO on a bus that
    runs non-ISO CAN FD.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Union

import can
from can import BusABC, BusState, CanProtocol, Message
from can.broadcastmanager import (LimitedDurationCyclicSendTaskABC, ModifiableCyclicTaskABC,
                                  RestartableCyclicTaskABC)
from can.exceptions import CanInitializationError, CanOperationError

from .client import PeriodicJob, SyncCanClient, _settings_of
from .config import load_settings
from .errors import CanClientError, RequestRefused
from .frames import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_RAW_DLC_SHIFT,
                     Frame, Outgoing, TxResult, fd_length, matches)
from .pacing import Pacer
from .rest import RestClient

log = logging.getLogger("ser2netweb_can")
FILTERS_MAX = 64          # (id, mask) pairs the server takes for one client
_TRUE = ("1", "true", "yes", "on")


def _flag(value: Any) -> Optional[bool]:
    """A switch from an argument or a config file ("true", 1, ...); None stays None."""
    if value is None or isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE


def _server_filters(filters: Optional[Sequence[Dict[str, Any]]]) -> List[tuple]:
    """python-can's filters as the server's (can_id, mask) pairs (same matching)."""
    out = []
    for f in filters or ():
        can_id, mask = int(f["can_id"]), int(f["can_mask"])
        can_id &= ~(CAN_EFF_FLAG | CAN_RTR_FLAG | CAN_ERR_FLAG)
        mask &= ~(CAN_EFF_FLAG | CAN_RTR_FLAG | CAN_ERR_FLAG)
        if "extended" in f:
            mask |= CAN_EFF_FLAG
            if f["extended"]:
                can_id |= CAN_EFF_FLAG
        out.append((can_id, mask))
    return out


def _other(key: str, got: Any, wanted: Any) -> bool:
    if key.endswith("sample_point"):
        return bool(got and wanted) and abs(float(got) - float(wanted)) > 0.006
    if key.endswith("sjw") and not (got and wanted):     # (0: the adapter's choice)
        return False
    return bool(got != wanted)


def _for_server(filters: List[tuple]) -> List[tuple]:
    """More filters than the server takes: none there, the bus object picks the frames."""
    return filters if len(filters) <= FILTERS_MAX else []


class Ser2netwebBus(BusABC):
    """A CAN bus of a ser2netweb server (see the module text)."""

    def __init__(self, channel: Any = None, can_filters: Optional[Sequence[Any]] = None, *,
                 url: Optional[str] = None, token: Optional[str] = None,
                 profile: Optional[str] = None, ca_file: Optional[str] = None,
                 fingerprint: Optional[str] = None, receive_own_messages: Any = False,
                 receive_error_frames: Any = True, bitrate: Optional[int] = None,
                 fd: Any = None, data_bitrate: Optional[int] = None, timing: Any = None,
                 listen_only: Any = None, state: Any = None, apply_settings: Any = True,
                 tx_confirm: Any = False, preserve_gaps: Any = True,
                 open_timeout: float = 10.0, **kwargs: Any) -> None:
        settings = load_settings(url=url, token=token, ca_file=ca_file,
                                 fingerprint=fingerprint, profile=profile)
        bus_name = str(channel) if channel not in (None, "") else settings.bus
        if not bus_name:
            raise CanInitializationError("ser2netweb: name the bus (channel=...)")
        if not settings.url:
            raise CanInitializationError("ser2netweb: no server URL (url=..., SER2NETWEB_URL "
                                         "or the ser2netweb-can.ini file)")
        self.channel = bus_name
        self.url = settings.url
        self.receive_own_messages = bool(_flag(receive_own_messages))
        self.receive_error_frames = bool(_flag(receive_error_frames))
        self.tx_confirm = bool(_flag(tx_confirm))
        self.preserve_gaps = bool(_flag(preserve_gaps))
        self.lost = 0                       # frames lost on the way (server or client)
        self._tx_error: Optional[CanOperationError] = None
        self._sw_filters: List[tuple] = _server_filters(can_filters)
        try:
            self._client = SyncCanClient(
                settings.url, bus_name, settings.token, tls=settings.tls(),
                filters=_for_server(self._sw_filters), errors=self.receive_error_frames,
                own=self.receive_own_messages, open_timeout=float(open_timeout))
        except (CanClientError, ValueError, OSError) as e:
            raise CanInitializationError(f"ser2netweb: {e}") from None
        inner = self._client.client
        self._pacer = Pacer(max_age_ms=inner.tx_option("max_age_ms", 0),
                            round_trip=lambda: inner.clock.rtt_ns / 1e9 if inner.clock else 0.0)
        try:
            self._apply_settings(bitrate, _flag(fd), data_bitrate, timing, _flag(listen_only),
                                 state, bool(_flag(apply_settings)))
        except BaseException:
            self._client.close()
            raise
        actual = _settings_of(self._client.snapshot)
        self._can_protocol = (CanProtocol.CAN_FD_NON_ISO if actual.get("fd_non_iso")
                              else CanProtocol.CAN_FD) if actual.get("fd") else CanProtocol.CAN_20
        self.channel_info = f"ser2netweb {self.url} bus {self._client.bus_name}"
        kwargs.pop("interface", None)
        super().__init__(channel=bus_name, can_filters=can_filters, **kwargs)

    # ------------------------------------------------------------------ settings
    def _apply_settings(self, bitrate: Optional[int], fd: Optional[bool],
                        data_bitrate: Optional[int], timing: Any, listen_only: Optional[bool],
                        state: Any, apply: bool) -> None:
        want: Dict[str, Any] = {}
        if timing is not None:
            if hasattr(timing, "nom_bitrate"):   # can.BitTimingFd
                want.update(bitrate=timing.nom_bitrate, sample_point=timing.nom_sample_point / 100,
                            sjw=timing.nom_sjw, fd=True, data_bitrate=timing.data_bitrate,
                            data_sample_point=timing.data_sample_point / 100,
                            data_sjw=timing.data_sjw)
            else:                                 # can.BitTiming
                want.update(bitrate=timing.bitrate, sample_point=timing.sample_point / 100,
                            sjw=timing.sjw)
        if bitrate is not None:
            want["bitrate"] = int(bitrate)
        if fd is not None:
            want["fd"] = fd
        if data_bitrate is not None:
            want["data_bitrate"] = int(data_bitrate)
        if isinstance(state, str):
            try:
                state = BusState[state.strip().upper()]
            except KeyError:
                raise CanInitializationError(
                    f"ser2netweb: state is {', '.join(s.name for s in BusState)}, not "
                    f"{state!r}") from None
        if state is BusState.PASSIVE:
            want["listen_only"] = True
        elif state is BusState.ACTIVE:
            want["listen_only"] = False
        if listen_only is not None:
            want["listen_only"] = listen_only
        if not want:
            return
        actual = (_settings_of(self._client.snapshot)
                  or _settings_of(self._client.snapshot, "wanted"))
        if not actual:
            log.warning("ser2netweb bus %s: the server does not say which settings the bus "
                        "runs, so %s were not applied", self.channel, ", ".join(sorted(want)))
            return
        changes = {k: v for k, v in want.items() if actual.get(k) != v and not (
            k.endswith("sample_point") and abs(float(actual.get(k) or 0) - v) < 1e-3)}
        if not changes:
            return
        text = ", ".join(f"{k} {actual.get(k)!r} -> {v!r}" for k, v in changes.items())
        if not apply:
            log.warning("ser2netweb bus %s runs other settings than asked (%s); "
                        "apply_settings=False leaves them", self.channel, text)
            return
        try:
            reply = self._client.settings(**changes)
        except RequestRefused as e:
            raise CanInitializationError(
                f"ser2netweb bus {self.channel}: it runs other settings than asked ({text}) and "
                f"changing them was refused: {e.code}{' (' + e.detail + ')' if e.detail else ''}"
                ". Ask an admin, use the settings the bus has, or pass apply_settings=False"
            ) from None
        except CanClientError as e:
            raise CanInitializationError(f"ser2netweb bus {self.channel}: {e}") from None
        got = _settings_of(reply)
        part = reply.get("settings")
        if isinstance(part, dict) and part.get("differs"):
            wrong = ", ".join(f"{k} {got.get(k)!r} instead of {changes[k]!r}" for k in changes
                              if k in got and _other(k, got[k], changes[k]))
            if wrong:
                raise CanInitializationError(f"ser2netweb bus {self.channel}: the adapter does "
                                             f"not run what was asked: {wrong}")
        log.info("ser2netweb bus %s: settings changed (%s)", self.channel, text)

    # ------------------------------------------------------------------ state
    @property
    def link_state(self) -> str:
        """The CAN controller's state: error-active, error-warning, error-passive, bus-off,
        stopped, unknown."""
        link = self._client.snapshot.get("link")
        return str(link.get("state", "unknown")) if isinstance(link, dict) else "unknown"

    @property
    def snapshot(self) -> Dict[str, Any]:
        """The bus's status as the server last told it."""
        return self._client.snapshot

    @property
    def state(self) -> BusState:
        snap = self._client.snapshot
        if str(snap.get("state", "running")) not in ("running", "starting") or \
                self.link_state in ("bus-off", "stopped"):
            return BusState.ERROR
        if _settings_of(snap).get("listen_only"):
            return BusState.PASSIVE
        return BusState.ACTIVE

    @state.setter
    def state(self, new_state: BusState) -> None:
        raise CanOperationError("ser2netweb: the bus is shared; change its mode with "
                                "`ser2netweb-can set` (or listen_only=... when opening it)")

    # ------------------------------------------------------------------ receiving
    def _recv_internal(self, timeout: Optional[float]) -> tuple:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            left = None if deadline is None else max(deadline - time.monotonic(), 0.0)
            item = self._client.recv(left)
            if item is None:
                if self._client.closed:
                    raise CanOperationError(f"ser2netweb bus {self.channel}: "
                                            f"{self._client.client.closed_reason or 'closed'}")
                return None, True
            if isinstance(item, Frame):
                if item.error or matches(self._sw_filters, item.can_id):
                    return self._message(item), True
            elif item.kind == "gap" and (item.data.get("filtered") or self._sw_filters):
                # (frames the filter would have left out are among them: not "lost")
                log.warning("ser2netweb bus %s: the server no longer had some frames of the "
                            "bus, up to %s that the filters let through", self.channel,
                            item.data.get("missed") or 0)
            elif item.kind in ("lost", "gap"):
                n = int(item.data.get("count") or item.data.get("missed") or 0)
                self.lost += n
                if item.data.get("reset"):
                    log.warning("ser2netweb bus %s: the bus started anew while the connection "
                                "was down%s", self.channel,
                                f"; {n} frame(s) of it were gone" if n else "")
                else:
                    log.warning("ser2netweb bus %s: %s frame(s) lost on the way", self.channel,
                                n or "some")
            if deadline is not None and time.monotonic() >= deadline:
                return None, True

    def _message(self, f: Frame) -> Message:
        stamp = self._client.to_local_ns(f.ts) / 1e9
        if f.error:
            return Message(timestamp=stamp, arbitration_id=f.id, is_extended_id=False,
                           is_error_frame=True, dlc=f.length, data=f.data, channel=self.channel,
                           is_rx=True)
        # (a classic frame of 8 bytes that carried a DLC of 9..15: msg.dlc is that DLC)
        return Message(timestamp=stamp, arbitration_id=f.id, is_extended_id=f.extended,
                       is_remote_frame=f.remote,
                       dlc=f.raw_dlc if not f.fd and f.length == 8 and f.raw_dlc > 8
                       else f.length,
                       data=None if f.remote else f.data, is_fd=f.fd, bitrate_switch=f.brs,
                       error_state_indicator=f.esi, channel=self.channel,
                       is_rx=not self._client.is_own(f))

    def _apply_filters(self, filters: Optional[Sequence[Any]]) -> None:
        wanted = _server_filters(filters)
        client = getattr(self, "_client", None)
        there = _for_server(wanted)
        if client is None or tuple(there) == client.client.filters:
            self._sw_filters = wanted
            return
        # (until the server has them: what either lets through, for a recv() meanwhile)
        before = self._sw_filters
        self._sw_filters = before + wanted if before and wanted else []
        try:
            client.subscribe(filters=there)
            self._sw_filters = wanted
        except CanClientError as e:
            self._sw_filters = before
            raise CanOperationError(f"ser2netweb: the filters were not taken: {e}") from None

    # ------------------------------------------------------------------ sending
    def _outgoing(self, msg: Message, gap: int = 0) -> Outgoing:
        if msg.is_error_frame:
            raise CanOperationError("ser2netweb: error frames cannot be sent")
        can_id = int(msg.arbitration_id) | (CAN_EFF_FLAG if msg.is_extended_id else 0)
        if msg.is_remote_frame:
            return Outgoing(can_id | CAN_RTR_FLAG, b"", 0, int(msg.dlc), gap_us=gap)
        data = bytes(msg.data)
        if msg.is_fd:
            return Outgoing(can_id, data, F_FD | (F_BRS if msg.bitrate_switch else 0),
                            fd_length(len(data)), gap_us=gap)
        dlc = int(msg.dlc or 0)
        if len(data) == 8 and 8 < dlc <= 15:    # (cc-len8-dlc: the bus must run it)
            return Outgoing(can_id, data, dlc << F_RAW_DLC_SHIFT, 8, gap_us=gap)
        return Outgoing(can_id, data, 0, len(data), gap_us=gap)

    def _check_sendable(self) -> None:
        if self._tx_error is not None:
            error, self._tx_error = self._tx_error, None
            raise error
        if not self._sending_off():
            return
        # (no event tells when an admin switches transmission on: the server is asked)
        try:
            self._client.status()
        except CanClientError as e:
            log.debug("ser2netweb bus %s: status: %s", self.channel, e)
            return
        self._sending_off(refuse=True)

    def _sending_off(self, refuse: bool = False) -> bool:
        """Whether nothing can be sent on the bus as its status was last told."""
        snap = self._client.snapshot
        tx = snap.get("tx")
        off = isinstance(tx, dict) and tx.get("enabled") is False
        listens = bool(_settings_of(snap).get("listen_only"))
        if refuse and off:
            raise CanOperationError(f"ser2netweb bus {self.channel}: transmission is off on "
                                    "this bus (an admin switches it on)")
        if refuse and listens:
            raise CanOperationError(f"ser2netweb bus {self.channel}: the adapter only listens; "
                                    "nothing can be sent until it takes part in the bus")
        return off or listens

    def send(self, msg: Message, timeout: Optional[float] = None) -> None:
        self._check_sendable()
        gap = self._pacer.gap_us(time.perf_counter_ns()) if self.preserve_gaps else 0
        try:
            out = self._outgoing(msg, gap).checked()
        except ValueError as e:
            raise CanOperationError(f"ser2netweb: {e}") from None
        if self.tx_confirm or (timeout is not None and timeout > 0):
            try:
                result = self._client.send([out], timeout or 5.0)[0]
            except CanClientError as e:
                raise CanOperationError(f"ser2netweb: {e}") from None
            if not result.ok:
                raise CanOperationError(self._failure(out, result))
            return
        self._pacer.handed()
        self._client.submit([out], self._on_result)

    def _failure(self, out: Outgoing, r: TxResult) -> str:
        return (f"ser2netweb bus {self.channel}: frame 0x{out.can_id & 0x1FFFFFFF:X} not "
                f"sent: {r.result}{' (' + r.detail + ')' if r.detail else ''}")

    def _on_result(self, r: TxResult) -> None:
        self._pacer.result(r)
        if not r.ok:
            text = (f"ser2netweb bus {self.channel}: a frame was not sent: {r.result}"
                    f"{' (' + r.detail + ')' if r.detail else ''}")
            log.warning("%s", text)
            self._tx_error = CanOperationError(text + " (reported at the next send)")

    def flush_tx_buffer(self) -> None:
        try:
            self._client.flush()
        except CanClientError as e:
            raise CanOperationError(f"ser2netweb: {e}") from None

    # ------------------------------------------------------------------ periodic
    def _send_periodic_internal(self, msgs: Union[Sequence[Message], Message], period: float,
                                duration: Optional[float] = None, autostart: Any = True,
                                modifier_callback: Any = None) -> Any:
        messages = [msgs] if isinstance(msgs, Message) else list(msgs)
        # python-can before `autostart` gives the modifier_callback in its place
        older = autostart is None or callable(autostart)
        if older:
            modifier_callback, autostart = autostart, True
        if modifier_callback is not None or len(messages) != 1:
            rest = (modifier_callback,) if older else (autostart, modifier_callback)
            return super()._send_periodic_internal(msgs, period, duration, *rest)
        return ServerPeriodicTask(self, messages[0], period, duration, autostart)

    # ------------------------------------------------------------------ the end
    def shutdown(self) -> None:
        if self._is_shutdown:
            return
        super().shutdown()
        self._client.close()

    @staticmethod
    def _detect_available_configs() -> List[Any]:
        """The buses of the server named by SER2NETWEB_URL / the config file (none when it
        names none or does not answer within 3 s)."""
        try:
            s = load_settings()
            if not s.url:
                return []
            rest = RestClient(s.url, s.token, s.tls(), timeout=3.0)
            return [{"interface": "ser2netweb", "channel": str(b.get("name") or b.get("id")),
                     "url": s.url}      # (all of it goes to can.Bus: arguments only)
                    for b in rest.buses()]
        except Exception:
            return []


class ServerPeriodicTask(LimitedDurationCyclicSendTaskABC, RestartableCyclicTaskABC,
                         ModifiableCyclicTaskABC):
    """send_periodic as a periodic job of the server: the frames leave next to the adapter,
    at absolute deadlines (no drift), whatever the network does."""

    def __init__(self, bus: Ser2netwebBus, message: Message, period: float,
                 duration: Optional[float], autostart: bool = True) -> None:
        super().__init__([message], period, duration)
        self.bus = bus
        self._job: Optional[PeriodicJob] = None
        if autostart:
            self.start()

    def _count(self) -> int:
        if not self.duration:
            return 0
        return max(1, round(self.duration / self.period))

    def _frame(self) -> Outgoing:
        return self.bus._outgoing(self.messages[0]).checked()

    def start(self) -> None:
        if self._job is not None:
            return
        try:
            self._job = self.bus._client.periodic_add(self._frame(), self.period,
                                                      self._count())
        except (CanClientError, ValueError) as e:
            raise CanOperationError(f"ser2netweb: the periodic frame was refused: {e}"
                                    ) from None

    def stop(self) -> None:
        job, self._job = self._job, None
        if job is not None:
            try:
                self.bus._client.periodic_remove(job)
            except CanClientError as e:
                log.warning("ser2netweb bus %s: a periodic frame was not removed, the server "
                            "may go on sending it until this bus is shut down: %s",
                            self.bus.channel, e)

    def modify_data(self, messages: Union[Sequence[Message], Message]) -> None:
        """The new data from the job's next beat on: the server keeps its timing and its
        count, and the task stays the bus's (python-can's stop wraps self.stop, so this
        never stops and starts it)."""
        super().modify_data(messages)
        if self._job is not None:
            try:
                self.bus._client.periodic_update(self._job, self._frame())
            except (CanClientError, ValueError) as e:
                raise CanOperationError(f"ser2netweb: the new data was refused: {e}"
                                        ) from None


__all__ = ["Ser2netwebBus", "ServerPeriodicTask", "can"]
