"""`ser2netweb history ...`: the traffic history on the command line (standard library only:
it runs before any dependency is loaded, also beside a running ser2netweb).

    ser2netweb history verify <folder|zip> [--anchor TEXT] [--json]
    ser2netweb history export <folder|zip> --format FMT [--from T] [--to T] [filters]
                              [--gzip] [-o FILE]

`verify` checks the hash chain of a line's history folder (data/history/<key>), of every line in
data/history, or of a raw archive (.zip) downloaded from a History tab: exit status 0 when
it is intact, 1 when it is broken (which segment, and why), 2 when it can't be read or holds
no traffic history (another folder, another .zip). With
--anchor (a chain head as anchors.log or the file next to an upload has it) the line must
still hold what that head covered: the newest segments removed or cut are found too, and
so is a line whose files are all gone. data/history is checked against the newest head of
each line in its anchors.log (a line deleted by an admin is not looked for), so a line
folder removed whole is found as well.

`export` writes a line's history (its folder, or a raw archive) in one of the download
formats (export.FORMATS: text, csv, jsonl, pcapng, candump, asc, trc, blf, raw,
sessions-csv, sessions-json) to a file or the standard output: exit status 0, 2 when it
can't be read (also in the middle: a block that is damaged; the file it began is then
deleted, one that was there before stays) or the format or a filter is no such thing.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import stat
import sys
import zipfile
from typing import Any, Iterable, Optional

from . import export, marks
from .export import line_kind
from .reader import (HistoryReader, anchors_log, parse_anchor, parse_anchors_digest,
                     verify_path)
from .segment import MANIFEST, list_segments, while_busy

ANCHORS = "anchors.log"


def _lines(folder: str) -> list[str]:
    """The line folders in data/history (a folder that is none itself)."""
    if os.path.isfile(os.path.join(folder, MANIFEST)) or list_segments(folder):
        return []
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names
            if n[:2] in ("m-", "c-") and _is_dir(os.path.join(folder, n))]


def _is_dir(path: str) -> bool:
    """os.path.isdir(), also for one that may not be looked at (reading it says why)."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _check_folder(folder: str) -> None:
    """Raise OSError for a folder that is there but can't be read (it would look empty)."""
    try:
        if MANIFEST in os.listdir(folder):
            while_busy(open, os.path.join(folder, MANIFEST), "rb").close()
    except FileNotFoundError:
        pass   # (gone: what a chain head says of it decides)


def _holds_nothing(path: str) -> bool:
    """Is there neither a manifest nor a segment in a folder or .zip (no line's history)?"""
    if os.path.isdir(path):
        return not _is_line(path)
    with HistoryReader(path) as reader:
        return reader.manifest() is None and not reader._src.segments()


NO_HISTORY = "it holds no traffic history"


def _size(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB"


def _audit_digest(data_dir: str) -> Optional[tuple[int, str]]:
    """The newest record of anchors.log in the audit log of a data folder (audit.log, then
    audit.log.1 ...), None when there is none."""
    for name in ["audit.log"] + [f"audit.log.{i}" for i in range(1, 10)]:
        try:
            with open(os.path.join(data_dir, name), encoding="utf-8", errors="replace") as fh:
                rows = fh.read().split("\n")
        except OSError:
            continue
        for row in reversed(rows):
            parts = row.split("\t")
            if len(parts) >= 4 and parts[2] == "history_anchors":
                got = parse_anchors_digest(parts[3])
                if got is not None:
                    return got
    return None


def _anchors(folder: str) -> tuple[dict[str, dict[str, Any]], list[str], bool]:
    """(the chain heads of data/history/anchors.log, notes, whether it is broken): against
    the audit log next to data/history when there is one (only the lines it confirms),
    else the lines whose hash chain holds (said in a note)."""
    try:
        with open(os.path.join(folder, ANCHORS), encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return {}, [], False
    digest = _audit_digest(os.path.dirname(os.path.abspath(folder)))
    got = anchors_log(text, digest)
    notes = []
    if digest is None:
        notes.append(f"{ANCHORS}: no record of it in an audit log next to {folder}: its chain "
                     "heads are not confirmed (only its own hash chain is checked)")
        return got["chained"], notes, False
    if got["problem"]:
        notes.append(f"{ANCHORS}: BROKEN: {got['problem']}")
    if got["unconfirmed"]:
        notes.append(f"{ANCHORS}: lines the audit log has no record of (not used): "
                     + ", ".join(sorted(got["unconfirmed"])))
    return got["heads"], notes, bool(got["problem"])


def _is_line(folder: str) -> bool:
    return os.path.isfile(os.path.join(folder, MANIFEST)) or bool(list_segments(folder))


def _text(path: str, r: dict[str, Any]) -> str:
    name = r.get("key") or os.path.basename(os.path.normpath(path))
    if r["status"] == "empty":
        return f"{name}: empty (nothing recorded)"
    if not r["ok"]:
        return f"{name}: BROKEN at segment {r['broken_at']}: {r['problem']}"
    span = (f"segment {r['first_seq']}" if r["first_seq"] == r["last_seq"]
            else f"segments {r['first_seq']} to {r['last_seq']}")
    tail = "; the newest is still being written" if r.get("open") else ""
    if r.get("anchor") == "matched":
        tail += "; it holds what the chain head covered"
    elif r.get("anchor") == "gone":
        tail += "; the chain head's segment was dropped since (not checked)"
    if r.get("warning"):
        tail += f"\n  note: {r['warning']}"
    return f"{name}: verified, {span} ({_size(r['bytes'])}){tail}"


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="ser2netweb history",
        description="The traffic history of ser2netweb's mappings and CAN buses.")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    v = sub.add_parser(
        "verify", help="check the hash chain of a history folder or raw archive",
        description="Check the hash chain and the checksums of a line's traffic history: "
                    "its folder (data/history/<key>), data/history itself (every line), or "
                    "a raw archive (.zip). It finds segments changed, removed or put in "
                    "from elsewhere, also in the middle; it is no protection against "
                    "whoever can rewrite the whole folder (root). Exit status: 0 intact, "
                    "1 broken, 2 unreadable or no traffic history.")
    v.add_argument("path", help="a line's history folder, data/history, or a .zip")
    v.add_argument("--anchor", metavar="TEXT",
                   help="a chain head to check against, as data/history/anchors.log or the "
                        "file next to an upload has it: \"<key> seq=N size=N records=N "
                        "chain=<hex> ts=N\"")
    v.add_argument("--json", action="store_true", help="print the result as JSON")
    e = sub.add_parser(
        "export", help="write a line's history as text, CSV, JSON Lines, pcapng, a CAN log, "
                       "a raw archive or its sessions",
        description="Write a line's traffic history (its folder data/history/<key>, or a raw "
                    "archive .zip) in a download format, with the History tab's filters. "
                    "Times: RFC 3339 (2026-12-12T19:52:07+03:00; without an offset this "
                    "computer's local time) or epoch ns.")
    e.add_argument("path", help="a line's history folder or a raw archive (.zip)")
    e.add_argument("--format", "-f", required=True, choices=list(export.FORMATS))
    e.add_argument("--output", "-o", metavar="FILE", help="the file (default: the standard "
                                                          "output)")
    e.add_argument("--from", dest="start", metavar="TIME", help="records from this time, or from "
                                                             "mark:<id> / no:<record number>")
    e.add_argument("--to", dest="end", metavar="TIME", help="records up to this time (or as "
                                                         "--from)")
    e.add_argument("--session", type=int, help="one session's records (and the device's of "
                                               "its time)")
    e.add_argument("--dir", choices=["to", "from", "A>B", "B>A"],
                   help="data records of this direction only")
    e.add_argument("--type", metavar="T,T", help="record types (session_open, to_device, "
                                                 "from_device, can_rx, line_event, gap, ...)")
    e.add_argument("--text", metavar="TEXT", help="data containing this text")
    e.add_argument("--hex", metavar="HEX", help="data containing these bytes (\"01 03\")")
    e.add_argument("--can-id", metavar="ID", help="CAN identifier (hex; 29-bit ends in x)")
    e.add_argument("--can-mask", metavar="MASK", help="the bits of --can-id compared (hex)")
    e.add_argument("--modbus", action="store_true", help="decode Modbus RTU / TCP (text, "
                                                         "csv, jsonl)")
    e.add_argument("--content", choices=list(export.CONTENT_MODES), default="hex",
                   help="text: the bytes as hex, as text or both")
    e.add_argument("--encoding", default="utf-8", help="the text of the bytes (a mapping's "
                                                       "console encoding)")
    e.add_argument("--utc", action="store_true", help="times in UTC (default: local time)")
    e.add_argument("--gzip", action="store_true", help="gzip-compress it")
    args = p.parse_args(argv)
    if args.command == "export":
        return _export(args)
    if args.command != "verify":
        p.print_help()
        return 2
    path = args.path
    anchor = None
    if args.anchor is not None:
        anchor = parse_anchor(args.anchor)
        if anchor is None:
            print(f"ser2netweb history: --anchor {args.anchor!r} is not a chain head",
                  file=sys.stderr)
            return 2
    if not os.path.exists(path) and (anchor is None or not os.path.isdir(
            os.path.dirname(os.path.abspath(path)))):   # (a line folder gone is checked)
        print(f"ser2netweb history: {path}: no such file or folder", file=sys.stderr)
        return 2
    try:
        if os.path.isdir(path):
            _check_folder(path)
    except OSError as e:
        print(f"ser2netweb history: {path}: can't be read: {e}", file=sys.stderr)
        return 2
    jobs: list[tuple[str, Optional[dict[str, Any]]]] = []
    notes: list[str] = []
    anchors_broken = False
    if os.path.isdir(path) and not _is_line(path):
        if anchor is not None:
            # (a line folder emptied, or data/history with a line's head: that line's
            # folder, there or not)
            if os.path.basename(os.path.normpath(path)) != anchor["key"]:
                jobs = [(os.path.join(path, anchor["key"]), anchor)]
        else:
            heads, notes, anchors_broken = _anchors(path)
            keys = {os.path.basename(p) for p in _lines(path)} | set(heads)
            jobs = [(os.path.join(path, k), heads.get(k)) for k in sorted(keys)]
            if not jobs and not line_kind(os.path.basename(os.path.abspath(path))) and \
                    not os.path.exists(os.path.join(path, ANCHORS)):
                print(f"ser2netweb history: {path}: {NO_HISTORY} (a line's folder "
                      "data/history/<key>, data/history itself or a raw archive .zip)",
                      file=sys.stderr)
                return 2
    jobs = jobs or [(path, anchor)]
    results = []
    for one, head in jobs:
        try:
            if os.path.isdir(one):
                _check_folder(one)
            elif head is None and _holds_nothing(one):
                raise ValueError(NO_HISTORY)
            results.append((one, verify_path(one, head)))
        except Exception as e:  # (an archive that is none, damaged, encrypted, too large)
            print(f"ser2netweb history: {one}: can't be read: {type(e).__name__}: {e}",
                  file=sys.stderr)
            return 2
    if args.json:
        doc: Any = results[0][1] if len(results) == 1 and jobs[0][0] == path else \
            {os.path.basename(os.path.normpath(p)): r for p, r in results}
        print(json.dumps(doc, indent=2, sort_keys=True))
    else:
        for one, r in results:
            print(_text(one, r))
    for note in notes:
        print(note, file=sys.stderr if args.json else sys.stdout)
    return 0 if all(r["ok"] for _p, r in results) and not anchors_broken else 1


def _check_output(path: str, output: str) -> None:
    """Raise ValueError for an output that is the history read, or lies in its folder."""
    if os.path.exists(output) and os.path.samefile(path, output):
        raise ValueError("the output is the history itself")
    if os.path.isdir(path):
        folder = os.path.normcase(os.path.realpath(path))
        target = os.path.normcase(os.path.realpath(output))
        if target.startswith(os.path.join(folder, "")):
            raise ValueError("the output is in the history's own folder")


def _write(output: str, pieces: Iterable[bytes]) -> None:
    """The pieces into the file `output`. It is made beside it and takes its place once it
    is whole: when the export fails there is no file that looks whole and is not, and one
    that was there before stays (ValueError where no file can be made beside it). What is no
    regular file (/dev/stdout, a pipe) is written to as it is, and never removed."""
    target = os.path.realpath(output)   # (a link stays one)
    try:
        old: Optional[os.stat_result] = os.stat(output)
    except FileNotFoundError:
        old = None
    if old is not None and (not stat.S_ISREG(old.st_mode)
                            or output.startswith(("/dev/std", "/dev/fd/", "/proc/"))):
        with open(output, "wb") as fh:
            for piece in pieces:
                fh.write(piece)
        return
    folder = os.path.dirname(target)
    part = os.path.join(folder, f"history-{os.getpid()}-{secrets.token_hex(4)}.part")
    try:
        fh = open(part, "xb")
    except OSError as e:
        raise ValueError(f"the output can't be written: no file can be made in {folder} "
                         f"({e.strerror or e}); without -o it goes to the standard output"
                         ) from e
    try:
        with fh:
            for piece in pieces:
                fh.write(piece)
        if old is not None:
            with contextlib.suppress(OSError):
                os.chmod(part, stat.S_IMODE(old.st_mode))
        os.replace(part, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(part)
        raise


def _export(args: argparse.Namespace) -> int:
    path = args.path
    if not os.path.exists(path):
        print(f"ser2netweb history: {path}: no such file or folder", file=sys.stderr)
        return 2
    try:
        refs = [marks.is_reference(t) for t in (args.start, args.end)]
        start, end = (None if ref else export.parse_time(t)
                      for ref, t in zip(refs, (args.start, args.end), strict=True))
        can_id = can_mask = None
        if args.can_id:
            from ..can.frame import parse_id
            can_id = parse_id(args.can_id)
        if args.can_mask:
            can_mask = int(args.can_mask.removeprefix("0x"), 16)
        filters = {"session": args.session, "direction": args.dir,
                   "types": [t for t in args.type.split(",") if t.strip()] if args.type
                   else None, "text": args.text, "hex": args.hex, "can_id": can_id,
                   "can_mask": can_mask}
        if os.path.isdir(path):
            _check_folder(path)
        if _holds_nothing(path):
            raise ValueError(f"{NO_HISTORY} (a line's folder data/history/<key>, or a raw "
                             "archive .zip)")
        if args.output:
            _check_output(path, args.output)
        with HistoryReader(path) as reader:
            if refs[0]:   # (mark:<id>, no:<record>)
                start = marks.time_of(reader, args.start, None)
            if refs[1]:
                end = marks.time_of(reader, args.end, None)
            pieces = export.iter_export(reader, args.format, start, end, filters, args.gzip,
                                        modbus=args.modbus, content=args.content,
                                        encoding=args.encoding, utc=args.utc)
            if args.output:
                _write(args.output, pieces)
            else:
                out = sys.stdout.buffer
                for piece in pieces:
                    out.write(piece)
                out.flush()
    except (OSError, EOFError, zipfile.BadZipFile, ValueError, export.FormatUnavailable,
            export.ExportError, marks.NoMark) as e:
        print(f"ser2netweb history: {path}: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
