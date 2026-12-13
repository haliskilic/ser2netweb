"""The file name template of an archive destination: where on the destination a file of a
line's history goes.

    render(template, values, start_ns, end_ns, tz=None) -> "plc1/Line_1/2026-12-13/..."

A template is free text with fields in braces; "/" makes subfolders:

    {node}       this node's name (Settings -> Web UI, else the host name)
    {host}       the host name
    {line}       the mapping's or CAN bus's name
    {line_id}    its id
    {port}       its serial port (the last part of a path: ttyUSB0, COM3) or CAN channel
    {tcp}        a mapping's TCP port (a connect-out mapping's remote port)
    {kind}       mapping | can
    {date}       the file's first record's day (2026-12-13)          local time
    {time}       ... and time of day (095800)                        local time
    {start}      the first record's time (20261213-095800)           local time
    {end}        the last record's time                              local time
    {date:FMT}   the first record's time as strftime FMT ({date:%Y/%m} makes two folders)
    {utc_date}   {date} in UTC
    {utc_time}   {time} in UTC
    {seq}        the file's number for this destination and line (000001, 000002, ...)
    {ext}        the format's extension, ".gz" added when gzipped (log, csv.gz, zip, ...)

Local time is this computer's time zone (`tz` for another). What a field gives and the free
text are made safe for every kind of destination: each part of the path keeps letters,
digits and . _ - + = @ , ( ) ~; anything else becomes "_" (also a part that is only dots,
and Windows' reserved names such as CON or COM1). A file's name always ends in its
format's extension ({ext} is added when the template does not end with it). Lengths are
counted in UTF-8 bytes: a field's text at most FIELD_MAX, a folder's name PART_MAX, a
file's name NAME_MAX (the middle cut out, the start, the times and the extension stay). A file whose name is taken already gets
"-2", "-3", ... before its extension (with_suffix): ser2netweb never writes over a file.
Standard library only.
"""
from __future__ import annotations

import datetime
import re
import string
from typing import Any, Iterable, Optional

from ...i18n import _

DEFAULT = "{node}/{line}/{date}/{line}_{port}_{start}_{end}.{ext}"
BACKUP_DEFAULT = "{node}/config/{node}_config_{utc_date}_{utc_time}.{ext}"
FIELDS = ("node", "host", "line", "line_id", "port", "tcp", "kind", "date", "time", "start",
          "end", "utc_date", "utc_time", "seq", "ext")
# the fields a configuration backup's name may use (it belongs to no line and no records)
BACKUP_FIELDS = ("node", "host", "date", "time", "utc_date", "utc_time", "seq", "ext")
# the fields that make one file's name differ from the one before
CHANGING = frozenset({"time", "start", "end", "utc_time", "seq"})
TEMPLATE_MAX = 500
# Lengths in UTF-8 bytes (what filesystems and protocols count: 255 for a name on most
# filesystems and shares): a folder's name; a file's, with room for what is added to it
# (".<name>.<token>.part", "-1000", ".sha256"); a field's own text; the whole path (an S3
# key is at most 1024 bytes, with the destination's prefix)
PART_MAX = 240
NAME_MAX = 200
FIELD_MAX = 64
PATH_MAX = 900
SUFFIX_MAX = 1000       # "-2" ... "-1000": then the upload fails
_SAFE_PUNCT = frozenset("._-+=@,()~")
_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?")


class TemplateError(ValueError):
    """A template that is no template (the text says why, in the page's language)."""


def parse(template: str) -> list[tuple[str, Optional[str], str]]:
    """[(literal text, field or None, strftime format)] of a template. Raises
    TemplateError."""
    if not isinstance(template, str):
        raise TemplateError(_("The file name template must be text."))
    if len(template) > TEMPLATE_MAX:
        raise TemplateError(_("The file name template can have at most {0} characters.")
                            .format(TEMPLATE_MAX))
    if any(ord(c) < 32 or ord(c) == 127 for c in template):
        raise TemplateError(_("The file name template can’t have control characters."))
    out: list[tuple[str, Optional[str], str]] = []
    try:
        pieces = list(string.Formatter().parse(template))
    except ValueError:
        raise TemplateError(_("A brace in the file name template has no partner: write "
                              "fields as {name}.")) from None
    for literal, name, spec, conv in pieces:
        if name is None:
            out.append((literal, None, ""))
            continue
        if conv:
            raise TemplateError(_("{0} is not a field of the file name template.").format(
                "{" + name + "!" + conv + "}"))
        if name not in FIELDS:
            raise TemplateError(_("{0} is not a field of the file name template (fields: "
                                  "{1}).").format("{" + name + "}",
                                                  " ".join("{" + f + "}" for f in FIELDS)))
        if spec and name != "date":
            raise TemplateError(_("Only {{date}} takes a format, as in {{date:%Y/%m}}; {0} "
                                  "doesn’t.").format("{" + name + "}"))
        out.append((literal, name, spec or ""))
    return out


def problem(template: str, fields: Iterable[str] = FIELDS) -> Optional[str]:
    """Why `template` can't be used (None when it can): see parse(); `fields` the ones it
    may name."""
    try:
        pieces = parse(template)
    except TemplateError as e:
        return str(e)
    allowed = set(fields)
    for _lit, name, _spec in pieces:
        if name is not None and name not in allowed:
            return _("{0} can’t be used in this file name template.").format("{" + name + "}")
    if not "".join(lit for lit, _n, _s in pieces).replace("/", "").strip() and not any(
            n for _l, n, _s in pieces):
        return _("The file name template is empty.")
    if template.rstrip().endswith("/"):
        return _("The file name template must end with a file name, not with “/”.")
    return None


def changes(template: str) -> bool:
    """Does each file get a name of its own (a field that changes from file to file)?"""
    try:
        return any(name in CHANGING or (name == "date" and spec) for _l, name, spec in
                   parse(template))
    except TemplateError:
        return False


def safe_part(text: str) -> str:
    """One folder or file name made safe (see the module docstring)."""
    out = "".join(c if c.isalnum() or c in _SAFE_PUNCT else "_" for c in text)
    out = out.strip(" ")
    if not out.strip("."):
        out = out.replace(".", "_") if out else "_"
    if _RESERVED.fullmatch(out):
        out = "_" + out
    return fit(out, PART_MAX)


def _cut(text: str, limit: int) -> str:
    """The longest start of `text` of at most `limit` UTF-8 bytes (whole characters)."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore")


def fit(part: str, limit: int, keep: str = "") -> str:
    """A name of at most `limit` UTF-8 bytes: its middle cut out ("~" in its place), so the
    start and the end (the times, `keep`: the extension) stay."""
    if len(part.encode("utf-8")) <= limit:
        return part
    tail = keep if keep and part.endswith(keep) else ""
    stem = part[:len(part) - len(tail)] if tail else part
    room = limit - len(tail.encode("utf-8")) - 1
    if room < 2:
        return _cut(part, limit)
    head = _cut(stem, room // 2)
    end_room = room - len(head.encode("utf-8"))
    end = stem[::-1]
    end = _cut(end, end_room)[::-1] if end_room > 0 else ""
    return head + "~" + end + tail


def with_ext(path: str, ext: str) -> str:
    """`path` ending in ".<ext>" (the format's extension: added when the template's name
    does not end with it)."""
    if not ext or path.endswith("." + ext):
        return path
    return path + "." + ext


def _times(ns: Optional[int], tz: Optional[datetime.tzinfo]) -> tuple[datetime.datetime,
                                                                      datetime.datetime]:
    sec = (ns if ns is not None else 0) // 1_000_000_000
    utc = datetime.datetime.fromtimestamp(sec, datetime.timezone.utc)
    return (utc.astimezone(tz) if tz is not None else utc.astimezone()), utc


def values_of(start_ns: Optional[int], end_ns: Optional[int], values: dict[str, Any],
              tz: Optional[datetime.tzinfo] = None) -> dict[str, str]:
    """Every field's text: `values` (node, host, line, line_id, port, tcp, kind, seq, ext)
    and the times of the first and last records (ns; local time, or `tz`)."""
    local, utc = _times(start_ns, tz)
    local_end, _utc_end = _times(end_ns if end_ns is not None else start_ns, tz)
    seq = values.get("seq")
    out = {k: "" if values.get(k) is None else _cut(str(values[k]), FIELD_MAX)
           for k in FIELDS}
    out.update(date=local.strftime("%Y-%m-%d"), time=local.strftime("%H%M%S"),
               start=local.strftime("%Y%m%d-%H%M%S"), end=local_end.strftime("%Y%m%d-%H%M%S"),
               utc_date=utc.strftime("%Y-%m-%d"), utc_time=utc.strftime("%H%M%S"),
               seq=f"{int(seq):06d}" if isinstance(seq, int) else str(seq or ""))
    port = out["port"]
    if "/" in port or "\\" in port:  # (a device path: its last part)
        out["port"] = re.split(r"[\\/]", port.rstrip("/\\"))[-1] or port
    return out


def render(template: str, values: dict[str, Any], start_ns: Optional[int],
           end_ns: Optional[int] = None, tz: Optional[datetime.tzinfo] = None) -> str:
    """The relative path ("a/b/c.log") a file goes to (see the module docstring), ending
    in ".<ext>" (values["ext"]), each part within its length in bytes. Raises
    TemplateError."""
    pieces = parse(template)
    text = values_of(start_ns, end_ns, values, tz)
    local, _utc = _times(start_ns, tz)
    raw: list[str] = []
    for literal, name, spec in pieces:
        raw.append(literal)
        if name is None:
            continue
        if name == "date" and spec:
            try:
                raw.append(local.strftime(spec))
            except ValueError:
                raise TemplateError(_("{0} is not a time format.").format(spec)) from None
        else:
            # (a field's own text makes no folder: a "/" in a name is part of the name)
            raw.append(text[name].replace("/", "_").replace("\\", "_"))
    joined = "".join(raw).replace("\\", "/")
    parts = [safe_part(p) for p in joined.split("/") if p.strip()]
    if not parts:
        raise TemplateError(_("The file name template gives no file name."))
    ext = str(values.get("ext") or "")
    parts[-1] = fit(with_ext(parts[-1], ext), NAME_MAX, "." + ext if ext else "")
    path = "/".join(parts)
    if len(path.encode("utf-8")) > PATH_MAX:
        raise TemplateError(_("The file name is longer than {0} bytes.").format(PATH_MAX))
    return path


def with_suffix(path: str, n: int, ext: str = "") -> str:
    """The n-th other name of a file whose name is taken (n >= 2): "-n" before its
    extension (`ext`, the format's: "log.gz"; else the last ".xyz"), "a/b.log" ->
    "a/b-2.log"."""
    folder, _sep, name = path.rpartition("/")
    if ext and name.endswith("." + ext) and len(name) > len(ext) + 1:
        stem, tail = name[:-len(ext) - 1], "." + ext
    elif "." in name.strip("."):
        stem, dot, last = name.rpartition(".")
        stem, tail = stem, dot + last
    else:
        stem, tail = name, ""
    return (folder + "/" if folder else "") + f"{stem}-{n}{tail}"


def preview(template: str, values: dict[str, Any], start_ns: int, end_ns: int,
            tz: Optional[datetime.tzinfo] = None) -> dict[str, Any]:
    """{"path": what render() gives, "error": "" or why not, "changes": changes()}."""
    try:
        return {"path": render(template, values, start_ns, end_ns, tz), "error": "",
                "changes": changes(template)}
    except TemplateError as e:
        return {"path": "", "error": str(e), "changes": False}


__all__ = ["DEFAULT", "BACKUP_DEFAULT", "FIELDS", "BACKUP_FIELDS", "TemplateError", "parse",
           "problem", "changes", "safe_part", "values_of", "render", "with_suffix", "preview"]
