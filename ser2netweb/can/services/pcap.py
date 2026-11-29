"""A live pcapng stream of a bus (LINKTYPE_CAN_SOCKETCAN, what Wireshark reads): the
section header and the bus's interface block when a client connects, then a packet block
per frame from then on (both directions, error frames too; formats.PcapngEncoder). Frames
a slow reader could not take are dropped and named in the next packet (epb_dropcount).

On TCP (services.pcap.port > 0), read only: `nc host port | wireshark -k -i -`. What a
client sends is ignored. The web API serves the same stream over authenticated HTTP:
pcapng_stream() is the generator for it."""
from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from ..formats.pcapng import PcapngEncoder
from ..frame import Frame
from ..hub import LoopSink
from .base import SINK_FRAMES, TcpClient, TcpService

MEDIA_TYPE = PcapngEncoder.media_type


def describe(hub: Any) -> str:
    """The interface description of a bus: its name, adapter and bit rate."""
    bus = hub.bus
    link = hub.link()
    actual = link.settings
    rate = (actual.bitrate if actual is not None else bus.bus.bitrate) or 0
    fd = actual.fd if actual is not None else bus.bus.fd
    adapter = link.name or bus.adapter.channel or bus.adapter.backend
    text = f"CAN bus {bus.label()} on {adapter}, {rate} bit/s"
    if fd:
        data = actual.data_bitrate if actual is not None else bus.bus.data_bitrate
        text += f", CAN FD {data} bit/s"
    return text


def encoder_for(hub: Any, name: str = "") -> tuple[PcapngEncoder, str]:
    name = name or hub.bus.label()
    return PcapngEncoder(buses=[name], descriptions={name: describe(hub)}), name


async def pcapng_stream(hub: Any, *, user: str, role: str = "viewer", peer: str = "",
                        kind: str = "pcap", bus_name: str = "",
                        maxlen: int = SINK_FRAMES) -> AsyncIterator[bytes]:
    """The bus's frames from now on as pcapng bytes: the header first, then the packets
    of each batch of frames, until the hub stops (its session gets a `closed` event) or
    the caller stops iterating (close the generator: aclose()). A session of the hub
    (`kind`, `user`, `role`, `peer`: who reads; it never sends) for as long as it runs.
    `bus_name`: the interface's name in the file (the bus's name)."""
    sink = LoopSink(asyncio.get_running_loop(), maxlen=maxlen)
    encoder, name = encoder_for(hub, bus_name)
    session = hub.open_session(kind, user, role, peer, False, sink, want_errors=True)
    try:
        yield encoder.head()
        while True:
            item = await sink.get()
            if item[0] == "frames":
                data = encoder.encode(item[1], name)
                if data:
                    yield data
            elif item[1] == "lost":
                encoder.note_dropped(int(item[2].get("count", 0)))
            elif item[1] == "closed":
                return
    finally:
        hub.close_session(session)


class PcapClient(TcpClient):
    want_errors = True

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.encoder, self.bus_name = encoder_for(self.service.hub)

    async def started(self) -> None:
        self.send(self.encoder.head())

    def frames(self, batch: list[Frame]) -> bytes:
        self.count_out(len(batch))
        return self.encoder.encode(batch, self.bus_name)

    def event(self, kind: str, data: dict[str, Any]) -> bytes:
        if kind == "lost":
            self.encoder.note_dropped(int(data.get("count", 0)))
        return b""


class PcapService(TcpService):
    name = "pcap"
    client_class = PcapClient

    def may_tx(self) -> bool:
        return False      # read only
