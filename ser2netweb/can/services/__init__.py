"""The network services of a CAN bus, each off until switched on (config: services.<name>):

  socketcand  the socketcand protocol on TCP (python-can's socketcand interface, SavvyCAN,
              anything that speaks it): raw, BCM, control and ISO-TP modes
  slcan       SLCAN (Lawicel) on TCP, with the CAN FD extension (python-can's slcan
              interface with socket://host:port, socat + slcand)
  cannelloni  cannelloni's UDP (with a configured peer) and TCP protocol
  pcap        a live pcapng stream on TCP (Wireshark: nc host port | wireshark -k -i -)

The manager (manager.CanManager) keeps one ServiceSet per running bus and brings it in
line with the bus's settings after every change: a service starts, stops, or takes a
change live (who may connect, whether clients may send, max_clients); one whose address or
port changed starts afresh. A bus that starts afresh keeps its listeners: their clients
are disconnected (their sessions end with the old hub) and new ones join the new hub.

The service modules are imported only when a service runs."""
from __future__ import annotations

import asyncio
import importlib
import logging
from typing import TYPE_CHECKING, Any, Optional

from ..config import SERVICE_PORTS, CanBusConfig, CanService

if TYPE_CHECKING:
    from .base import Service

NAMES = tuple(SERVICE_PORTS)       # socketcand, slcan, cannelloni, pcap
_CLASSES = {"socketcand": ("socketcand", "SocketcandService"),
            "slcan": ("slcan", "SlcanService"),
            "cannelloni": ("cannelloni", "CannelloniService"),
            "pcap": ("pcap", "PcapService")}


def wanted(name: str, svc: CanService) -> bool:
    """Whether a service of a bus is to run: switched on, with a port (pcap's 0: off; the
    web API's GET .../pcap serves the same stream to a token), cannelloni with UDP or
    TCP."""
    if svc.enabled is not True or not isinstance(svc.port, int) or svc.port <= 0:
        return False
    return not (name == "cannelloni" and not (svc.udp or svc.tcp))


def any_wanted(bus: CanBusConfig) -> bool:
    return any(wanted(name, getattr(bus.services, name)) for name in NAMES)


def off_snapshot(name: str, svc: CanService) -> dict[str, Any]:
    """The status of a service that does not run."""
    return {"enabled": svc.enabled is True, "state": "stopped", "error": "", "hint": "",
            "listen": "", "tx": svc.tx is True, "max_clients": svc.max_clients,
            "allowed_client_ips": list(svc.allowed_client_ips)
            if isinstance(svc.allowed_client_ips, list) else [],
            "since": None, "connections": 0, "clients": [], "frames_in": 0, "frames_out": 0,
            "errors": 0, "refused": 0, "lost": 0}


def services_snapshot(bus: CanBusConfig, services: Optional[ServiceSet] = None) -> dict:
    """The status of every service of a bus, by name."""
    running = services.services if services is not None else {}
    out = {}
    for name in NAMES:
        svc = running.get(name)
        out[name] = svc.snapshot() if svc is not None else off_snapshot(
            name, getattr(bus.services, name))
    return out


class ServiceSet:
    """The running services of one bus. apply(), stop() on the event loop."""

    def __init__(self, bus_id: str, log: logging.Logger) -> None:
        self.bus_id = bus_id
        self.log = log
        self.hub: Any = None
        self.bus: Optional[CanBusConfig] = None
        self.services: dict[str, Service] = {}

    async def apply(self, bus: CanBusConfig, hub: Any) -> None:
        """Bring the services in line with `bus` (a copy of its settings), served by
        `hub` (None: the bus does not run, and neither do its services)."""
        if hub is not self.hub:
            if self.hub is not None:
                self.detach()
            self.hub = hub
            if hub is not None:
                for each in self.services.values():
                    each.attached()
        self.bus = bus
        # first every service that stops or starts afresh (a port one gives up is free for
        # another), then those that start
        configs: dict[str, CanService] = {name: getattr(bus.services, name) for name in NAMES}
        want = {name for name, cfg in configs.items() if hub is not None and wanted(name, cfg)}
        for name in NAMES:
            running = self.services.get(name)
            if running is not None and (name not in want or not running.update(configs[name])):
                del self.services[name]
                await running.stop()
        for name in NAMES:
            if name in want and name not in self.services:
                module, cls = _CLASSES[name]
                kind = getattr(importlib.import_module(f"{__package__}.{module}"), cls)
                svc: Service = kind(self, configs[name])
                self.services[name] = svc
                await svc.start()

    def detach(self) -> None:
        """The hub is going away (the bus stops or starts afresh): every client's session
        ends with it; the listeners stay."""
        for svc in self.services.values():
            svc.detached()
        self.hub = None

    async def stop(self) -> None:
        services, self.services = list(self.services.values()), {}
        if services:
            await asyncio.gather(*(svc.stop() for svc in services))
        self.hub = None

    def snapshot(self) -> dict[str, Any]:
        if self.bus is None:
            return {}
        return services_snapshot(self.bus, self)
