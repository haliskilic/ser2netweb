"""CAN log files: writers and readers of the formats other CAN tools use.

    candump   can-utils' log (candump -L, canplayer, python-can)        .log
    asc       Vector ASC (CANalyzer, CANoe, python-can)                   .asc
    csv       ser2netweb's own columns (csvfile.COLUMNS); python-can's    .csv
    trc       PEAK TRC 2.1 (read: 1.0 .. 2.1)                             .trc
    pcapng    Wireshark (LINKTYPE_CAN_SOCKETCAN); read: pcapng and pcap   .pcapng
    blf       Vector BLF; written through python-can when it is installed .blf

    with open_writer("asc", path, buses=["can0"]) as w:
        w.write(frames, "can0")          # as often as wanted; close() ends the file
    for rec in open_reader(path):        # Record(frame, bus); format from the content
        ...

Everything here is pure: frames in, bytes out (and back); nothing touches a bus."""
from __future__ import annotations

import os
from typing import Any, NamedTuple

from ._base import (Channels, EncodedWriter, Encoder, FormatError, FormatUnavailable, Reader,
                    Record, Source, Writer, ns_text, parse_decimal)
from .asc import AscEncoder, AscReader
from .candump import CandumpEncoder, CandumpReader
from .csvfile import CsvEncoder, CsvReader
from .pcapng import LINKTYPE_CAN_SOCKETCAN, PcapngEncoder, PcapReader
from .trc import TrcEncoder, TrcReader


class FormatInfo(NamedTuple):
    name: str
    title: str
    extension: str
    media_type: str
    writable: bool
    needs: str          # the optional package writing it needs ("" none; all are read)


FORMATS: dict[str, FormatInfo] = {
    "candump": FormatInfo("candump", "candump log (can-utils)", ".log", "text/plain; charset=utf-8", True, ""),
    "asc": FormatInfo("asc", "Vector ASC", ".asc", "text/plain; charset=utf-8", True, ""),
    "csv": FormatInfo("csv", "CSV", ".csv", "text/csv; charset=utf-8", True, ""),
    "trc": FormatInfo("trc", "PEAK TRC 2.1", ".trc", "text/plain; charset=utf-8", True, ""),
    "pcapng": FormatInfo("pcapng", "pcapng (Wireshark)", ".pcapng", "application/x-pcapng", True, ""),
    "pcap": FormatInfo("pcap", "pcap (read only)", ".pcap", "application/vnd.tcpdump.pcap", False, ""),
    "blf": FormatInfo("blf", "Vector BLF", ".blf", "application/octet-stream", True, "python-can"),
}

_ENCODERS: dict[str, type[Encoder]] = {"candump": CandumpEncoder, "asc": AscEncoder,
                                       "csv": CsvEncoder, "trc": TrcEncoder, "pcapng": PcapngEncoder}
_READERS: dict[str, type[Reader]] = {"candump": CandumpReader, "asc": AscReader, "csv": CsvReader,
                                     "trc": TrcReader, "pcapng": PcapReader, "pcap": PcapReader}
_BY_EXTENSION = {".log": "candump", ".asc": "asc", ".csv": "csv", ".trc": "trc",
                 ".pcapng": "pcapng", ".pcap": "pcap", ".cap": "pcap", ".blf": "blf"}


def _known(fmt: str) -> FormatInfo:
    info = FORMATS.get(fmt)
    if info is None:
        raise ValueError(f"unknown CAN log format {fmt!r} (known: {', '.join(FORMATS)})")
    return info


def encoder(fmt: str, **opts: Any) -> Encoder:
    """The Encoder of a format (not BLF, which python-can writes to a file itself): what a
    live service turns frames into bytes with."""
    _known(fmt)
    if fmt not in _ENCODERS:
        raise ValueError(f"{fmt} has no streaming encoder")
    return _ENCODERS[fmt](**opts)


def open_writer(fmt: str, out: Source, **opts: Any) -> Writer:
    """A Writer of format `fmt` into `out` (a path or a binary file object). Options:
    start_ns, buses (all); direction, raw_dlc, default_bus (candump); tz (asc, trc); dialect (csv:
    "ser2netweb" or "python-can"); application, descriptions (pcapng); compression_level
    (blf). FormatUnavailable when the format needs a package that is missing."""
    info = _known(fmt)
    if not info.writable:
        raise ValueError(f"{info.title} files are read, not written")
    if fmt == "blf":
        from .blf import BlfWriter
        return BlfWriter(out, **opts)
    return EncodedWriter(out, encoder(fmt, **opts))


def detect(head: bytes, filename: str = "") -> str | None:
    """The format of a file from its first bytes (a few KiB), else from its name."""
    if head[:4] == b"\x0a\x0d\x0d\x0a":
        return "pcapng"
    if head[:4] in (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4", b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"):
        return "pcap"
    if head[:4] == b"LOGG":
        return "blf"
    text = head.decode("utf-8", "replace").lstrip("﻿")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][:20]
    low = [ln.lower() for ln in lines]
    if any(ln.startswith(("date ", "base hex", "base dec", "begin triggerblock")) for ln in low):
        return "asc"
    if any(ln.startswith(";$fileversion") for ln in low) or \
            (lines and lines[0].startswith(";") and any(ln.split()[0].endswith(")") for ln in lines
                                                        if not ln.startswith(";"))):
        return "trc"
    first = next((ln for ln in lines if not ln.startswith("#")), "")
    if first.startswith("(") and ")" in first and "#" in first:
        return "candump"
    if lines and "," in lines[0]:
        cols = {c.strip().lower() for c in lines[0].split(",")}
        if {"time", "id"} <= cols or {"timestamp", "arbitration_id"} <= cols:
            return "csv"
    return _BY_EXTENSION.get(os.path.splitext(filename)[1].lower())


def open_reader(source: Source, fmt: str | None = None, **opts: Any) -> Reader:
    """A Reader of a file (a path or a binary file object), of format `fmt` or the one its
    content shows. Options: tz (asc). FormatError when the format cannot be told."""
    if fmt is None:
        name = os.fspath(source) if isinstance(source, (str, os.PathLike)) else \
            str(getattr(source, "name", ""))
        if isinstance(source, (str, os.PathLike)):
            with open(source, "rb") as f:
                head = f.read(4096)
        elif getattr(source, "seekable", lambda: False)():
            pos = source.tell()
            head = source.read(4096)
            source.seek(pos)
        else:
            head = b""
        fmt = detect(head, name)
        if fmt is None:
            raise FormatError("not a CAN log file this server can read (candump, ASC, CSV, TRC, "
                              "pcapng, pcap, BLF)")
    _known(fmt)
    if fmt == "blf":
        from .blf import BlfReader
        return BlfReader(source)
    return _READERS[fmt](source, **opts)


def read_frames(source: Source, fmt: str | None = None, **opts: Any) -> list[Record]:
    """Every record of a file at once (for small files and tests)."""
    return list(open_reader(source, fmt, **opts))


__all__ = ["FORMATS", "LINKTYPE_CAN_SOCKETCAN", "AscEncoder", "AscReader", "CandumpEncoder",
           "CandumpReader", "Channels", "CsvEncoder", "CsvReader", "EncodedWriter", "Encoder",
           "FormatError", "FormatInfo", "FormatUnavailable", "PcapReader", "PcapngEncoder", "Reader",
           "Record", "Source", "TrcEncoder", "TrcReader", "Writer", "detect", "encoder", "ns_text",
           "open_reader", "open_writer", "parse_decimal", "read_frames"]
