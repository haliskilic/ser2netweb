"""The command ser2netweb-can: the CAN buses of a ser2netweb server from a terminal.

    ser2netweb-can buses
    ser2netweb-can status BUS
    ser2netweb-can dump BUS [--filter 123:7FF] [--format candump|json]
    ser2netweb-can send BUS 123#DEADBEEF [18DAF110#0102 123##1AABB 123#R4 123#1122334455667788_C]
    ser2netweb-can pcap BUS | wireshark -k -i -
    ser2netweb-can set BUS --bitrate 500000 [--fd --data-bitrate 2000000] [--listen-only|--normal]
                           [--cc-len8-dlc] [--fd-non-iso] [--tdc-mode auto [--tdco 15]] ...
    ser2netweb-can lock BUS --minutes 30 [--note "flashing the ECU"]
    ser2netweb-can unlock BUS
    ser2netweb-can attach BUS --vcan vcan0              (Linux)
    ser2netweb-can attach BUS --kvaser-virtual 0        (Kvaser virtual channel, CANlib)

The server and the token: --url / --token, else SER2NETWEB_URL / SER2NETWEB_TOKEN, else the
config file (ser2netweb_can.config). Exit status: 0 done, 1 not done (a frame not sent, a
request refused), 2 wrong arguments, 3 the server could not be used (address, token, TLS)."""
from __future__ import annotations

import argparse
import asyncio
import errno
import io
import json
import logging
import os
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

from . import candump
from ._version import __version__
from .client import MATCH_NOTHING, CanClient, SyncCanClient, _settings_of, merged_settings
from .config import config_file, load_settings
from .errors import (ApiError, AuthError, CanClientError, ConnectError, Forbidden, NotFound,
                     ProtocolMismatch, RequestRefused, TlsError, printable)
from .frames import Event, Frame, Outgoing, TxResult
from .rest import RestClient, bus_status

log = logging.getLogger("ser2netweb_can")
EXIT_FAILED, EXIT_USAGE, EXIT_SERVER = 1, 2, 3
MAX_AGE_MS = 2000      # the server's tx.max_age_ms when the bus does not tell its own
SESSION_QUEUE = 1000   # likewise its tx.session_queue
SEND_AHEAD = 500       # `send` hands over at most this many frames at a time
ECHO_MS = 3.0          # from a frame's end on the bus to its result, for a frame with a gap


class UsageError(Exception):
    """Wrong arguments: the text says what is wrong (exit status 2)."""


# ---------------------------------------------------------------------- arguments
def _common(p: argparse.ArgumentParser, top: bool) -> None:
    """The server options; accepted before and after the command (after it they win)."""
    d: Dict[str, Any] = {} if top else {"default": argparse.SUPPRESS}
    g = p.add_argument_group("server")
    g.add_argument("--url", help="the server, as the browser shows it (https://lab-pc:8080); "
                   "else SER2NETWEB_URL or the config file", **d)
    g.add_argument("--token", help="an API token of the server; else SER2NETWEB_TOKEN or the "
                   "config file", **d)
    g.add_argument("--profile", help="the section of the config file (default: [default])", **d)
    g.add_argument("--config", metavar="FILE", help=f"the config file (default: {config_file()})",
                   **d)
    g.add_argument("--ca-file", metavar="PEM", help="trust this CA for the server's certificate",
                   **d)
    g.add_argument("--fingerprint", metavar="SHA256",
                   help="accept exactly the certificate with this SHA-256 fingerprint", **d)
    g.add_argument("-v", "--verbose", action="store_true", help="say more", **d)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ser2netweb-can", description="The CAN buses of a ser2netweb server: list, watch, "
        "send, capture for Wireshark, change settings, lock, attach to a local interface.")
    p.add_argument("--version", action="version", version=f"ser2netweb-can {__version__}")
    _common(p, top=True)
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def command(name: str, help_text: str, bus: bool = True) -> argparse.ArgumentParser:
        c = sub.add_parser(name, help=help_text, description=help_text)
        _common(c, top=False)
        if bus:
            c.add_argument("bus", nargs="?", metavar="BUS",
                           help="the bus's name or id (default: bus = ... of the config file)")
        return c

    c = command("buses", "List the CAN buses of the server.", bus=False)
    c.add_argument("--json", action="store_true", help="the server's answer as JSON")

    c = command("status", "Show the status of a bus.")
    c.add_argument("--json", action="store_true", help="the server's answer as JSON")

    c = command("dump", "Print the frames of a bus (candump's log format, or JSON lines).")
    c.add_argument("--filter", action="append", default=[], metavar="ID:MASK",
                   help="only frames whose identifier & MASK == ID & MASK (hex; 8 digits or a "
                   "trailing x: 29-bit); more than one: any of them")
    c.add_argument("--format", choices=("candump", "json"), default="candump")
    c.add_argument("--no-errors", action="store_true", help="leave out error frames")
    c.add_argument("--own", action="store_true",
                   help="also the frames this command sends (none; for completeness)")
    c.add_argument("--count", type=int, default=0, metavar="N", help="stop after N frames")
    c.add_argument("--after", type=int, default=None, metavar="SEQ",
                   help="first the frames after sequence number SEQ the server still keeps "
                   "(0: all of them)")
    c.add_argument("--interface", metavar="NAME",
                   help="the interface name in the lines of the candump format (default: the "
                   "bus's name, its first 15 characters: canplayer takes no more)")
    c.add_argument("--clock", choices=("server", "local"), default="server",
                   help="time stamps on the server's clock (as stamped at the adapter, "
                   "default) or moved onto this computer's clock")

    c = command("send", "Send frames (cansend's syntax) and show what became of each.")
    c.add_argument("frames", nargs="+", metavar="FRAME",
                   help="123#DEADBEEF, 12345678#00 (29-bit), 123#R / 123#R4 (remote request), "
                   "123##1AABBCC (CAN FD; the digit after ## is 1 for bit rate switch), "
                   "123#1122334455667788_C (8 bytes with the DLC C, 9..F: a bus with "
                   "cc-len8-dlc)")
    c.add_argument("--repeat", type=int, default=1, metavar="N", help="send the frames N times")
    c.add_argument("--gap", type=float, default=0.0, metavar="MS",
                   help="at least this many ms between two frames on the bus")
    c.add_argument("--timeout", type=float, default=5.0, metavar="S",
                   help="wait this long for the results, after the time the gaps take "
                   "(default 5)")

    c = command("pcap", "Write the frames of a bus as pcapng to standard output "
                "(| wireshark -k -i -) or a file.")
    c.add_argument("--filter", action="append", default=[], metavar="ID:MASK",
                   help="as for dump")
    c.add_argument("--no-errors", action="store_true", help="leave out error frames")
    c.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead")
    c.add_argument("--count", type=int, default=0, metavar="N", help="stop after N frames")

    c = command("set", "Change the bit timing or the mode of a bus (needs the right to).")
    c.add_argument("--bitrate", type=int, metavar="BIT/S")
    c.add_argument("--sample-point", type=float, metavar="0.5-0.95")
    fd = c.add_mutually_exclusive_group()
    fd.add_argument("--fd", dest="fd", action="store_true", default=None, help="CAN FD on")
    fd.add_argument("--no-fd", dest="fd", action="store_false", help="CAN FD off")
    c.add_argument("--data-bitrate", type=int, metavar="BIT/S", help="CAN FD data bit rate")
    c.add_argument("--data-sample-point", type=float, metavar="0.5-0.95")
    mode = c.add_mutually_exclusive_group()
    mode.add_argument("--listen-only", dest="listen_only", action="store_true", default=None,
                      help="the adapter only listens (never acknowledges, never sends)")
    mode.add_argument("--normal", dest="listen_only", action="store_false",
                      help="the adapter takes part in the bus (acknowledges, may send)")
    shot = c.add_mutually_exclusive_group()
    shot.add_argument("--one-shot", dest="one_shot", action="store_true", default=None,
                      help="a frame is tried once only")
    shot.add_argument("--no-one-shot", dest="one_shot", action="store_false")
    c.add_argument("--restart-ms", type=int, metavar="MS",
                   help="leave bus-off by itself after MS (0: by hand)")
    tests = c.add_argument_group("modes for driver tests (refused with the reason where the "
                                 "adapter lacks one)")
    for on, off, dest, text in (
            ("--fd-non-iso", "--iso", "fd_non_iso",
             "CAN FD frames in the format before ISO 11898-1:2015 (needs CAN FD); --iso: ISO"),
            ("--cc-len8-dlc", "--no-cc-len8-dlc", "cc_len8_dlc",
             "a classic frame of 8 bytes may carry a DLC of 9 to 15, received and sent as such"),
            ("--loopback", "--no-loopback", "loopback",
             "what the adapter sends comes back to it, and nothing goes onto the bus"),
            ("--presume-ack", "--no-presume-ack", "presume_ack",
             "a frame nobody acknowledges counts as sent"),
            ("--triple-sampling", "--no-triple-sampling", "triple_sampling",
             "three samples per bit (classic CAN, low bit rates)")):
        pair = tests.add_mutually_exclusive_group()
        pair.add_argument(on, dest=dest, action="store_true", default=None, help=text)
        pair.add_argument(off, dest=dest, action="store_false")
    tests.add_argument("--tdc-mode", choices=("auto", "manual", "off", "default"),
                       help="transmitter delay compensation of the CAN FD data phase: auto "
                       "(the controller measures the delay; --tdco optional, else Linux "
                       "computes it), manual (give --tdcv and --tdco), off, default (the "
                       "driver's choice)")
    for name, text in (("tdcv", "the transmitter delay (manual TDC)"),
                       ("tdco", "the offset of the secondary sample point"),
                       ("tdcf", "the filter window")):
        tests.add_argument(f"--{name}", type=int, metavar="N",
                           help=f"{text}, in CAN clock periods (0 to 127)")

    c = command("lock", "Take the transmit and settings lock of a bus for your user.")
    c.add_argument("--minutes", type=float, required=True, metavar="N")
    c.add_argument("--note", default="", help="what for (shown to the others)")
    c.add_argument("--kind", choices=("tx", "config", "all"), default="all",
                   help="tx: only you may send; config: only you may change settings; all: both")

    c = command("unlock", "Give the lock of a bus back.")
    c.add_argument("--kind", choices=("tx", "config", "all"), default="all")

    c = command("attach", "Mirror a bus onto a local CAN interface, both ways, until Ctrl+C.")
    where = c.add_mutually_exclusive_group(required=True)
    where.add_argument("--vcan", metavar="IFACE", help="a SocketCAN interface (Linux): vcan0")
    where.add_argument("--kvaser-virtual", type=int, metavar="N",
                       help="channel N of a Kvaser virtual device (CANlib); the tool opens "
                       "another channel of the same device")
    c.add_argument("--no-errors", action="store_true", help="do not pass error frames on")
    c.add_argument("--no-pacing", action="store_true",
                   help="do not carry the gaps between locally written frames to the server")
    c.add_argument("--replay", action="store_true",
                   help="after a break of the connection, write the frames the server kept "
                   "meanwhile to the interface too, however old (else those older than 1 s "
                   "are left out and counted as lost)")
    c.add_argument("--stats", type=float, default=0.0, metavar="S",
                   help="print the counters every S seconds")
    return p


# ---------------------------------------------------------------------- helpers
class Context:
    def __init__(self, args: argparse.Namespace, out: TextIO, err: TextIO) -> None:
        self.args = args
        self.out = out
        self.err = err
        self.settings = load_settings(url=args.url, token=args.token, ca_file=args.ca_file,
                                      fingerprint=args.fingerprint, profile=args.profile,
                                      path=args.config)
        if not self.settings.url:
            raise UsageError("no server: give --url, set SER2NETWEB_URL or write url = ... "
                             f"into {args.config or config_file()}")

    @property
    def bus(self) -> str:
        bus = getattr(self.args, "bus", None) or self.settings.bus
        if not bus:
            raise UsageError("name the bus (ser2netweb-can buses lists them)")
        return str(bus)

    def rest(self) -> RestClient:
        s = self.settings
        return RestClient(s.url, s.token, s.tls())

    def client(self, **options: Any) -> CanClient:
        s = self.settings
        return CanClient(s.url, self.bus, s.token, tls=s.tls(), **options)


def _filters(texts: Sequence[str]) -> List[tuple]:
    try:
        return [candump.parse_filter(t) for t in texts]
    except ValueError as e:
        raise UsageError(str(e)) from None


def _part(d: Dict[str, Any], key: str) -> Dict[str, Any]:
    v = d.get(key)
    return v if isinstance(v, dict) else {}


def _items(d: Dict[str, Any], key: str) -> List[Any]:
    v = d.get(key)
    return v if isinstance(v, list) else []


def _kinds(kind: str) -> List[str]:
    return ["tx", "config"] if kind == "all" else [kind]


def _rate(v: Any) -> str:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return "?"
    return f"{n // 1000}k" if n % 1000 == 0 and n < 1_000_000 else (
        f"{n / 1e6:g}M" if n % 100_000 == 0 else str(n))


def _clean(data: Any) -> Any:
    """The server's answer with every text of it safe to write to a terminal."""
    if isinstance(data, str):
        return printable(data)
    if isinstance(data, dict):
        return {k: _clean(v) for k, v in data.items()}
    return [_clean(v) for v in data] if isinstance(data, list) else data


def _known(value: Any) -> str:
    """A status number as text: "-" when the adapter does not tell it."""
    return "-" if value is None else str(value)


def _stuck_text(tx: Dict[str, Any]) -> str:
    """The frame the transmit path waits for, candump-like, and for how long."""
    f = tx.get("stuck_frame") or {}
    frame = f"{f.get('id', '?')}#{str(f.get('data', '')).upper()}" + (
        " (CAN FD)" if f.get("fd") else "")
    since = tx.get("stuck_since")
    try:
        waited = f" for {max(0.0, time.time() - float(since)):.1f} s" if since else ""
    except (TypeError, ValueError):
        waited = ""
    return f"{frame} has waited for an acknowledgement{waited}"


def _settings_text(s: Dict[str, Any]) -> str:
    if not s:
        return "unknown"
    text = f"{s.get('bitrate', '?')} bit/s"
    if s.get("fd"):
        text += f", CAN FD {s.get('data_bitrate', '?')} bit/s"
    if s.get("fd") and s.get("fd_non_iso"):
        text += " non-ISO"
    text += ", listen only" if s.get("listen_only") else ", takes part in the bus"
    for key, name in (("one_shot", "one-shot"), ("cc_len8_dlc", "cc-len8-dlc"),
                      ("loopback", "loopback"), ("presume_ack", "presume-ack"),
                      ("triple_sampling", "triple sampling")):
        if s.get(key):
            text += f", {name}"
    mode = s.get("tdc_mode")
    if s.get("fd") and mode in ("auto", "manual", "off"):
        values = [f"{k} {s[k]}" for k in ("tdcv", "tdco", "tdcf")
                  if mode != "off" and isinstance(s.get(k), int) and s[k]]
        text += f", TDC {mode}" + (f" ({', '.join(values)})" if values else "")
    return text


def _event_text(ev: Event) -> str:
    d = _clean(ev.data)
    if ev.kind == "lost":
        return f"lost {d.get('count')} frame(s) ({d.get('where', 'server')})"
    if ev.kind == "gap":
        up_to, note = ("up to ", " (counted before the filter)") if d.get("filtered") else ("", "")
        if d.get("reset"):
            text = (f"the bus started anew after #{d.get('after_seq')}: its frames are "
                    "numbered from 1 again")
            if d.get("missed"):
                text += (f"; the server no longer had {up_to}{d.get('missed')} frame(s) of the "
                         f"new run{note}")
            return text
        return (f"the server no longer had {up_to}{d.get('missed')} frame(s) after "
                f"#{d.get('after_seq')}{note}")
    if ev.kind in ("disconnected", "closed"):
        return f"{ev.kind}: {d.get('reason', '')}"
    if ev.kind == "reconnected":
        return "connected again"
    return f"{ev.kind}: {json.dumps(d, default=str)[:300]}"


# ---------------------------------------------------------------------- commands
def cmd_buses(ctx: Context) -> int:
    buses = ctx.rest().buses()
    if ctx.args.json:
        ctx.out.write(json.dumps(buses, indent=2, default=str) + "\n")
        return 0
    buses = _clean(buses)
    rows = [("ID", "NAME", "STATE", "LINK", "BIT RATE", "MODE", "RX/S", "LOAD", "CLIENTS")]
    for b in buses:
        st = bus_status(b)
        actual = _settings_of(st) or _part(b, "bus")
        link = _part(st, "link")
        rates = _part(st, "rates")
        rate = _rate(actual.get("bitrate"))
        if actual.get("fd"):
            rate += "/" + _rate(actual.get("data_bitrate")) + " FD"
        sessions = st.get("sessions")
        rows.append((str(b.get("id", "")), str(b.get("name", "")), str(st.get("state", "?")),
                     str(link.get("state", "?")), rate,
                     "listen" if actual.get("listen_only") else "active",
                     f"{rates.get('rx_fps', 0):g}" if isinstance(rates.get("rx_fps"),
                                                                (int, float)) else "?",
                     f"{rates.get('load_percent', 0):.1f}%"
                     if isinstance(rates.get("load_percent"), (int, float)) else "?",
                     str(len(sessions)) if isinstance(sessions, list) else "?"))
    if len(rows) == 1:
        ctx.out.write("no CAN buses on this server\n")
        return 0
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        ctx.out.write("  ".join(r[i].ljust(widths[i]) for i in range(len(r))).rstrip() + "\n")
    return 0


def cmd_status(ctx: Context) -> int:
    rest = ctx.rest()
    bus = rest.bus(ctx.bus)
    st = rest.status(str(bus["id"]))
    if ctx.args.json:
        ctx.out.write(json.dumps(st, indent=2, default=str) + "\n")
        return 0
    bus, st = _clean(bus), _clean(st)
    w = ctx.out.write

    def part(key: str) -> Dict[str, Any]:
        return _part(st, key)

    w(f"{st.get('name') or bus.get('name')} ({bus['id']}): {st.get('state', '?')}"
      f"{' - ' + str(st['error']) if st.get('error') else ''}\n")
    a = part("adapter")
    w(f"  adapter   {a.get('name', '?')} {('(' + a['hardware'] + ')') if a.get('hardware') else ''}"
      f"  caps: {', '.join(a.get('caps') or []) or '-'}\n")
    link = part("link")
    w(f"  link      {link.get('state', '?')}  TEC {_known(link.get('tec'))}  "
      f"REC {_known(link.get('rec'))}  restarts {_known(link.get('restarts'))}  bus errors "
      f"{_known(link.get('bus_errors'))}\n")
    s = part("settings")
    w(f"  settings  {_settings_text(_settings_of(st))}\n")
    if s.get("differs"):
        w(f"            wanted: {_settings_text(_settings_of(st, 'wanted'))}\n")
    r = part("rates")
    w(f"  rates     rx {r.get('rx_fps', '?')}/s  tx {r.get('tx_fps', '?')}/s  errors "
      f"{r.get('err_fps', '?')}/s  load {r.get('load_percent', '?')} %\n")
    t = part("totals")
    w(f"  totals    rx {t.get('rx', '?')}  tx {t.get('tx', '?')}  errors {t.get('errors', '?')}"
      f"  dropped {t.get('dropped', '?')}\n")
    tx = part("tx")
    stuck = f"  STUCK: {_stuck_text(tx)}" if tx.get("stuck") else ""
    w(f"  transmit  {'on' if tx.get('enabled') else 'off'}; queued {tx.get('queued', 0)}, in "
      f"flight {tx.get('in_flight', 0)} of {tx.get('window', '?')}{stuck}\n")
    sessions = _items(st, "sessions")
    w(f"  clients   {len(sessions)}" + "".join(
        f"\n            {x.get('user', '?')} ({x.get('kind', '?')}, {x.get('role', '?')})"
        f"{' ' + str(x['peer']) if x.get('peer') else ''}" for x in sessions
        if isinstance(x, dict)) + "\n")
    for lk in _items(st, "locks"):
        if isinstance(lk, dict):
            until = lk.get("until")
            when = time.strftime("%H:%M", time.localtime(float(until))) if isinstance(
                until, (int, float)) else str(until)
            w(f"  locked    {','.join(lk.get('kinds') or [])} by {lk.get('user')} until {when}"
              f"{' - ' + str(lk['note']) if lk.get('note') else ''}\n")
    ring = part("ring")
    if ring:
        w(f"  kept      {ring.get('frames', '?')} frames (#{ring.get('first_seq', '?')}.."
          f"#{ring.get('last_seq', '?')})\n")
    return 0


async def _dump(ctx: Context) -> int:
    args = ctx.args
    client = ctx.client(filters=_filters(args.filter), errors=not args.no_errors,
                        own=args.own, after_seq=args.after)
    out, err = ctx.out, ctx.err
    count = 0
    try:
        await client.open()
        name = args.interface or client.bus_name
        async for item in client.stream():
            if isinstance(item, Frame):
                ns = client.to_local_ns(item.ts) if args.clock == "local" else item.ts
                if args.format == "json":
                    out.write(json.dumps(item.to_json()) + "\n")
                else:
                    out.write(candump.format_line(item, name, ns / 1e9) + "\n")
                count += 1
                if args.count and count >= args.count:
                    return 0
            elif args.format == "json":
                out.write(json.dumps({"event": item.kind, **item.data}, default=str) + "\n")
            else:
                err.write(f"# {_event_text(item)}\n")
                err.flush()
            if not len(client._buffer):
                out.flush()
        return _ended(ctx, client, count)
    finally:
        out.flush()
        await client.close()


def _ended(ctx: Context, client: CanClient, count: int) -> int:
    """The exit status when the server ended the stream for good (dump, pcap): 3 when the
    token, the bus or the server can no longer be used, else 1. Not done either way."""
    ctx.err.write(f"ser2netweb-can: the stream ended after {count} frame(s): "
                  f"{printable(client.closed_reason or 'closed')}\n")
    ctx.err.flush()
    if isinstance(client.closed_error, (AuthError, Forbidden, NotFound, ConnectError,
                                        ProtocolMismatch)):
        return EXIT_SERVER
    return EXIT_FAILED


async def _send(ctx: Context) -> int:
    args = ctx.args
    try:
        frames = [candump.parse_frame(t) for t in args.frames]
    except ValueError as e:
        raise UsageError(str(e)) from None
    if args.repeat < 1:
        raise UsageError("--repeat is 1 or more")
    if args.gap < 0:
        raise UsageError("--gap is 0 or more")
    gap_us = int(args.gap * 1000)
    todo: List[Outgoing] = []
    for _ in range(args.repeat):
        for f in frames:
            todo.append(f._replace(gap_us=gap_us if todo else 0))
    client = ctx.client(filters=MATCH_NOTHING, errors=False)
    try:
        await client.open()
        results = await _feed(client, todo, args.timeout)
    finally:
        await client.close()
    failed = 0
    for i, f in enumerate(todo):
        r = results[i]
        if r.ok:
            line = f"{candump.format_frame(f)}  sent (#{r.seq})"
        elif r.result == "timeout":   # (not refused, not sent yet)
            failed += 1
            line = (f"{candump.format_frame(f)}  NOT CONFIRMED in time (nobody acknowledges "
                    "it?): it is dropped now, unless the adapter already has it")
        else:
            failed += 1
            line = f"{candump.format_frame(f)}  NOT SENT: {r.result}" + (
                f" ({r.detail})" if r.detail else "")
        ctx.out.write(line + "\n")
    return EXIT_FAILED if failed else 0


async def _feed(client: CanClient, todo: List[Outgoing], timeout: float) -> List[TxResult]:
    """Hands the frames over as results come back: the server keeps only so many of a client
    waiting (tx.session_queue). Each gets a max age that covers the frames and gaps before
    it: the bus's own counts from when a frame reaches the server, and those whose turn comes
    later than that would expire. Ends when no frame went out for `timeout` seconds longer
    than the ones handed over take."""
    base = client.tx_option("max_age_ms", MAX_AGE_MS)
    most = max(1, min(SEND_AHEAD, client.tx_option("session_queue", SESSION_QUEUE) // 2))
    bitrate = _settings_of(client.snapshot).get("bitrate")
    if isinstance(bitrate, bool) or not isinstance(bitrate, (int, float)) or bitrate <= 0:
        bitrate = 10_000          # (not told: the slowest usual one)
    results: List[TxResult] = []
    waiting: Dict[asyncio.Future[TxResult], Tuple[int, float]] = {}   # -> index, ms it takes
    done: Dict[int, TxResult] = {}
    ahead_ms = 0.0                # what the frames in `waiting` take, at most
    went_out = time.monotonic()
    handed = 0
    while handed < len(todo) or waiting:
        batch: List[Outgoing] = []
        costs: List[float] = []
        while handed + len(batch) < len(todo) and len(waiting) + len(batch) < most:
            f = todo[handed + len(batch)]
            gap_ms = f.gap_us / 1000.0
            if ahead_ms or gap_ms:     # (nothing before it: the bus's own max age)
                f = f._replace(max_age_ms=min(base + int(ahead_ms + gap_ms) + 1, 0xFFFFFFFF))
            costs.append(gap_ms + (ECHO_MS if gap_ms else 0.0)
                         + (80 + 10 * f.length) * 1000.0 / bitrate)   # its bits, at most
            ahead_ms += costs[-1]
            batch.append(f)
        for i, fut in enumerate(client.submit(batch)):
            waiting[fut] = (handed, costs[i])
            handed += 1
        left = went_out + timeout + ahead_ms / 1000.0 - time.monotonic()
        ended, _pending = await asyncio.wait(waiting, timeout=max(0.0, left),
                                             return_when=asyncio.FIRST_COMPLETED)
        if not ended:
            break
        for fut in ended:
            index, cost = waiting.pop(fut)
            ahead_ms = max(0.0, ahead_ms - cost)
            done[index] = fut.result()
            if done[index].ok:
                went_out = time.monotonic()
        if not waiting:
            ahead_ms = 0.0
    for i in range(len(todo)):
        results.append(done.get(i) or (TxResult(0, "timeout") if i < handed else TxResult(
            0, "not-tried", detail="the frames before it were not confirmed")))
    return results


def cmd_pcap(ctx: Context) -> int:
    if not ctx.args.output and ctx.out.isatty():
        raise UsageError("pcapng is binary: pipe it (| wireshark -k -i -) or use -o FILE")
    return asyncio.run(_pcap(ctx))


def _sink(ctx: Context) -> Any:
    if ctx.args.output:
        return open(ctx.args.output, "wb")
    return getattr(ctx.out, "buffer", ctx.out)


async def _pcap(ctx: Context) -> int:
    from .pcapng import PcapngWriter
    args = ctx.args
    client = ctx.client(filters=_filters(args.filter), errors=not args.no_errors)
    sink: Any = None
    try:
        await client.open()
        # (only now: an earlier capture stays when the bus can't be read)
        sink = _sink(ctx)
        writer = PcapngWriter(sink, client.bus_name,
                              f"ser2netweb {ctx.settings.url} bus {client.bus_name}",
                              f"ser2netweb-can {__version__}")
        writer.header()
        sink.flush()
        dropped = 0
        count = 0
        try:
            async for item in client.stream():
                if isinstance(item, Frame):
                    writer.frame(item, dropped)
                    dropped = 0
                    count += 1
                    if args.count and count >= args.count:
                        return 0
                else:
                    if item.kind in ("lost", "gap") and not item.data.get("filtered"):
                        dropped += int(item.data.get("count") or item.data.get("missed") or 0)
                    ctx.err.write(f"# {_event_text(item)}\n")
                    ctx.err.flush()
                if not len(client._buffer):
                    sink.flush()
            return _ended(ctx, client, count)
        finally:
            writer.end()
            sink.flush()
    finally:
        try:
            if args.output and sink is not None:
                sink.close()
        finally:
            await client.close()


def cmd_set(ctx: Context) -> int:
    a = ctx.args
    changes = {k: v for k, v in (
        ("bitrate", a.bitrate), ("sample_point", a.sample_point), ("fd", a.fd),
        ("data_bitrate", a.data_bitrate), ("data_sample_point", a.data_sample_point),
        ("listen_only", a.listen_only), ("one_shot", a.one_shot),
        ("restart_ms", a.restart_ms), ("fd_non_iso", a.fd_non_iso),
        ("cc_len8_dlc", a.cc_len8_dlc), ("loopback", a.loopback),
        ("presume_ack", a.presume_ack), ("triple_sampling", a.triple_sampling),
        ("tdc_mode", "" if a.tdc_mode == "default" else a.tdc_mode), ("tdcv", a.tdcv),
        ("tdco", a.tdco), ("tdcf", a.tdcf)) if v is not None}
    if not changes:
        raise UsageError("nothing to change: give --bitrate, --fd, --listen-only, ...")
    for name in ("tdcv", "tdco", "tdcf"):
        value: Optional[int] = getattr(a, name)
        if value is not None and not 0 <= value <= 127:
            raise UsageError(f"--{name} is 0 to 127")
    rest = ctx.rest()
    bus = rest.bus(ctx.bus)
    bus_id = str(bus["id"])
    st = rest.status(bus_id)
    answer = rest.put_settings(bus_id, merged_settings(
        _settings_of(st, "wanted") or _settings_of(st), changes))
    after = rest.status(bus_id)
    ctx.out.write(f"{printable(bus.get('name') or bus_id)}: "
                  f"{_settings_text(_settings_of(after))}\n")
    # (the server's answer: {"settings": {"ok": false, "warning": why}} when the adapter
    # refused them, a mode it lacks for one: the bus then keeps what it had)
    result = answer.get("settings") if isinstance(answer, dict) else None
    if isinstance(result, dict) and result.get("ok") is False:
        ctx.out.write(f"  not applied: {printable(result.get('warning') or 'refused')}\n")
        return EXIT_FAILED
    s = after.get("settings")
    if isinstance(s, dict) and s.get("differs"):
        ctx.out.write(f"  the adapter does not run what was asked: wanted "
                      f"{_settings_text(_settings_of(after, 'wanted'))}\n")
        return EXIT_FAILED
    return 0


def cmd_lock(ctx: Context) -> int:
    if ctx.args.minutes <= 0:
        raise UsageError("--minutes is above 0")
    rest = ctx.rest()
    bus = rest.bus(ctx.bus)
    kinds = _kinds(ctx.args.kind)
    answer = rest.lock(str(bus["id"]), ctx.args.minutes, ctx.args.note, kinds)
    lock = answer.get("lock") if isinstance(answer, dict) else None   # {id, lock, locks}
    until = lock.get("until") if isinstance(lock, dict) else None
    when = (time.strftime("%H:%M", time.localtime(float(until)))
            if isinstance(until, (int, float)) else f"in {ctx.args.minutes:g} min")
    ctx.out.write(f"{printable(bus.get('name') or bus['id'])}: locked ({', '.join(kinds)}) until {when}\n")
    return 0


def cmd_unlock(ctx: Context) -> int:
    rest = ctx.rest()
    bus = rest.bus(ctx.bus)
    kinds = _kinds(ctx.args.kind)
    answer = _clean(rest.unlock(str(bus["id"]), None if ctx.args.kind == "all" else kinds))
    name = printable(bus.get("name") or bus["id"])
    released = answer.get("released") if isinstance(answer, dict) else None
    if not isinstance(released, list):     # (a server that does not tell)
        released = kinds
    if released:
        ctx.out.write(f"{name}: unlocked ({', '.join(str(k) for k in released)})\n")
    others = [lk for lk in _items(answer if isinstance(answer, dict) else {}, "locks")
              if isinstance(lk, dict) and set(lk.get("kinds") or []) & set(kinds)]
    for lk in others:
        ctx.out.write(f"{name}: still locked ({', '.join(lk.get('kinds') or [])}) by "
                      f"{lk.get('user')}\n")
    if not released and not others:
        ctx.out.write(f"{name}: was not locked\n")
    return EXIT_FAILED if others else 0


def cmd_attach(ctx: Context) -> int:
    from .bridge import Bridge, BridgeError
    a = ctx.args
    port: Any
    if a.vcan is not None:
        from .bridge_vcan import VcanPort
        try:
            port = VcanPort(a.vcan)
        except BridgeError as e:
            ctx.err.write(f"ser2netweb-can: {e}\n")
            return EXIT_FAILED
    else:
        from .bridge_kvaser import KvaserVirtualPort
        port = KvaserVirtualPort(a.kvaser_virtual)
    s = ctx.settings
    client = SyncCanClient(s.url, ctx.bus, s.token, tls=s.tls(), errors=not a.no_errors,
                           own=False)
    bridge = Bridge(client, port, errors=not a.no_errors, pacing=not a.no_pacing,
                    replay=a.replay)
    try:
        try:
            bridge.start()
        except BridgeError as e:
            ctx.err.write(f"ser2netweb-can: {e}\n")
            return EXIT_FAILED
        ctx.err.write(f"bus {printable(client.bus_name)} <-> {port.name}: "
                      f"{_settings_text(_settings_of(client.snapshot))}; Ctrl+C ends it\n")
        ctx.err.flush()
        next_stats = time.monotonic() + a.stats if a.stats > 0 else None
        try:
            while not bridge.wait(0.5):
                if next_stats is not None and time.monotonic() >= next_stats:
                    ctx.err.write(f"{bridge.summary()}\n")
                    ctx.err.flush()
                    next_stats += a.stats
        except KeyboardInterrupt:
            pass
    finally:
        bridge.stop()
        client.close()
    ctx.err.write(f"{bridge.summary()}\n")
    if bridge.error:
        ctx.err.write(f"ser2netweb-can: the bridge stopped: {bridge.error}\n")
        return EXIT_FAILED
    return 0


COMMANDS = {"buses": cmd_buses, "status": cmd_status, "set": cmd_set, "lock": cmd_lock,
            "unlock": cmd_unlock, "attach": cmd_attach,
            "dump": lambda ctx: asyncio.run(_dump(ctx)),
            "send": lambda ctx: asyncio.run(_send(ctx)),
            "pcap": cmd_pcap}


def main(argv: Optional[Sequence[str]] = None, out: Optional[TextIO] = None,
         err: Optional[TextIO] = None) -> int:
    for stream in ([] if out else [sys.stdout]) + ([] if err else [sys.stderr]):
        # a name the terminal's code page lacks (Windows, redirected) is written as \\u...
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    out = out or sys.stdout
    err = err or sys.stderr
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="ser2netweb-can: %(message)s", stream=err)
    try:
        ctx = Context(args, out, err)
        return int(COMMANDS[args.command](ctx) or 0)
    except UsageError as e:
        err.write(f"ser2netweb-can: {e}\n")
        return EXIT_USAGE
    except ValueError as e:     # a URL, a fingerprint, the config file
        err.write(f"ser2netweb-can: {e}\n")
        return EXIT_USAGE
    except (ConnectError, TlsError, NotFound) as e:
        err.write(f"ser2netweb-can: {e}\n")
        return EXIT_SERVER
    except ApiError as e:
        err.write(f"ser2netweb-can: {e}\n")
        return EXIT_SERVER if e.status in (401, 403) else EXIT_FAILED
    except (RequestRefused, CanClientError) as e:
        err.write(f"ser2netweb-can: {e}\n")
        return EXIT_FAILED
    except KeyboardInterrupt:
        return 130
    except OSError as e:
        # (| head): the reader is gone; Windows calls that EINVAL
        if isinstance(e, BrokenPipeError) or (e.errno == errno.EINVAL and not e.filename
                                              and not getattr(args, "output", None)):
            with _devnull() as fh:
                os.dup2(fh.fileno(), sys.stdout.fileno())
            return 0
        err.write(f"ser2netweb-can: {e}\n")      # (the file of pcap -o, a full disk)
        return EXIT_FAILED


def _devnull() -> Any:
    return open(os.devnull, "w")


if __name__ == "__main__":
    sys.exit(main())
