"""What the CAN bus page's Tools tab and bit-timing box show of each job (jobs.job_kinds):
its title, what it does, and its parameters as form fields, made from the job's own
parameter dataclass (every field, its default) with a label in the page's language. A
parameter a form does not show can still be given as JSON ("Other parameters"), so the
forms never lag behind the jobs."""
from __future__ import annotations

import dataclasses
import types
import typing
from typing import Any

from ...i18n import _

# kinds in the order the Tools tab offers them (the bit-rate scan is in the Bit timing tab)
TOOL_ORDER = ("canfdtest", "sequence", "id-sweep", "generator", "latency", "expect",
              "responder", "timing-matrix")
# parameters that have a fixed set of values
CHOICES: dict[str, tuple[str, ...]] = {
    "clock": ("auto", "hardware", "software"), "byteorder": ("little", "big"),
    "id_mode": ("fixed", "increment", "random"), "len_mode": ("fixed", "increment", "random"),
    "data_mode": ("fixed", "increment", "random"), "exchange": ("echo", "listen")}
# list parameters given as JSON (lists of objects), and as lines of candump frames
JSON_LISTS = {"rules", "steps"}
FRAME_LINES = {"expected", "stimulus"}
# parameters a form leaves to "Other parameters" (JSON): rarely needed
HIDDEN = {"seed", "max_outstanding", "max_problems", "steps", "buckets", "bucket_us"}


def titles() -> dict[str, tuple[str, str]]:
    """kind -> (title, one sentence), in the page's language."""
    return {
        "canfdtest": (_("Echo test (canfdtest host)"), _(
            "Pings the device with counting frames and checks every answer it sends back "
            "(each byte + 1, as canfdtest -v does on the device): order, content, loss and "
            "the round-trip time.")),
        "sequence": (_("Counter check (cansequence)"), _(
            "Listens to a frame the device sends with a counter in it and reports every gap, "
            "repeat and step backwards; sends nothing.")),
        "id-sweep": (_("Identifier sweep (acceptance filters)"), _(
            "Sends probes over ranges of identifiers and records which ones the device "
            "reacts to, against what its filters should let through.")),
        "generator": (_("Load generator (cangen)"), _(
            "Sends frames with fixed, counting or random identifiers, lengths and data, in "
            "bursts or at a bus load you set.")),
        "latency": (_("Request → response time"), _(
            "Sends a request, waits for the response, and measures the time between them "
            "with the adapter’s own clock where it has one.")),
        "expect": (_("Expected frames"), _(
            "Compares what comes on the bus with the frames you expect, byte by byte and in "
            "time; optionally sends a stimulus first.")),
        "responder": (_("Responder"), _(
            "Answers frames that match its rules with a reply of its own, after a delay, at "
            "most so many times; also answers remote requests.")),
        "timing-matrix": (_("Bit-timing matrix"), _(
            "Sets the bus up with each bit timing of a list in turn and runs a short echo "
            "test (or listens) with each; reports which ones work.")),
        "bitrate-scan": (_("Find the bit rate"), _(
            "Listens at common bit rates in turn (the adapter never acknowledges or "
            "sends) and reports at which ones valid frames come.")),
    }


def labels() -> dict[str, str]:
    """parameter name -> its label, in the page's language."""
    return {
        "ping_id": _("Ping ID"), "pong_id": _("Answer ID (blank: ping ID + 1)"),
        "extended": _("29-bit IDs"), "fd": _("CAN FD"), "brs": _("bit rate switch (BRS)"),
        "length": _("Data length (0: 8, CAN FD 64)"), "vary_length": _("every length in turn"),
        "in_flight": _("Frames out at once"), "count": _("How many (0: no limit)"),
        "duration_s": _("For at most (s, 0: no limit)"),
        "reply_timeout_ms": _("An answer is lost after (ms)"),
        "ignore_other": _("other frames on the bus are no fault"),
        "stop_on_error": _("stop at the first fault"), "clock": _("Time stamps"),
        "id": _("ID"), "mask": _("Mask (hex, blank: exactly the ID)"),
        "offset": _("Counter’s first byte"), "width": _("Counter’s bytes"),
        "byteorder": _("Byte order"), "step": _("Step"),
        "modulus": _("Wraps at (0: 256 to the power of its bytes)"),
        "idle_timeout_s": _("End after silence of (s, 0: never)"),
        "max_problems": _("End after this many problems (0: never)"),
        "ids": _("Identifiers (ranges: 100-1FF, 18DA0000x-18DA00FFx)"),
        "filters": _("The device’s filters (ID/mask, e.g. 120/7F0)"),
        "neighbours": _("each filter’s ID and its one-bit-off neighbours"),
        "both_formats": _("each probe in the other format too (11 / 29 bit)"),
        "rtr": _("remote frames"), "data": _("Data (hex)"),
        "reply_id": _("The device answers with ID (blank: probe ID + offset)"),
        "reply_offset": _("Answer ID offset"), "max_probes": _("Probes at most"),
        "id_mode": _("ID"), "id_min": _("ID from"), "id_max": _("ID to"),
        "mix_formats": _("mix 11-bit and 29-bit IDs"), "len_mode": _("Length"),
        "raw_dlc": _("DLC 9..15 on classic frames"), "data_mode": _("Data"),
        "gap_ms": _("Gap between bursts (ms)"), "burst": _("Frames per burst"),
        "target_load_percent": _("Bus load to make (percent; 0: bursts and gaps)"),
        "seed": _("Random seed (0: new)"), "max_outstanding": _("Frames queued at most"),
        "bitrates": _("Bit rates (bit/s, comma-separated)"),
        "sample_points": _("Sample points (0.875, …; blank: the adapter’s)"),
        "data_bitrates": _("CAN FD data bit rates"),
        "data_sample_points": _("CAN FD data sample points"),
        "exchange": _("How each one is tested"), "rounds": _("Echo rounds per setting"),
        "listen_ms": _("Listen per setting (ms)"),
        "min_frames": _("Valid frames that count as found"),
        "settle_ms": _("Wait after setting up (ms)"),
        "step_timeout_s": _("At most per setting (s)"),
        "stop_on_fail": _("stop at the first setting that fails"),
        "request_id": _("Request ID"), "request_data": _("Request data (hex)"),
        "response_id": _("Response ID"), "response_mask": _("Response mask (hex)"),
        "response_data": _("Response starts with (hex)"),
        "interval_ms": _("Between requests (ms)"), "timeout_ms": _("No response after (ms)"),
        "max_us": _("Pass when every response came within (µs, 0: no verdict)"),
        "expected": _("Expected frames (one per line: 123#0102, 123#R, 123##1AABB)"),
        "stimulus": _("Stimulus sent first (one per line)"),
        "window_ms": _("Listen for (ms, 0: automatic)"), "ordered": _("in this order"),
        "tolerance_ms": _("Time tolerance (ms)"),
        "all_ids": _("every other identifier counts as extra"),
        "rules": _("Rules (JSON)"), "max_total": _("End after this many replies (0: never)"),
        "sample_point": _("Sample point (0: the adapter’s)"), "dwell_ms": _("Listen per bit rate (ms)"),
        "stop_at_first": _("stop at the first bit rate with frames"),
        "keep_found": _("keep the bit rate found"),
    }


def choice_labels() -> dict[str, str]:
    return {"auto": _("automatic"), "hardware": _("the adapter’s clock"),
            "software": _("the computer’s clock"), "little": _("little endian"),
            "big": _("big endian"), "fixed": _("fixed"), "increment": _("counting"),
            "random": _("random"), "echo": _("echo test with the device"),
            "listen": _("listen for valid frames")}


def _kind_of(hint: Any) -> str:
    origin = typing.get_origin(hint)
    args = typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        inner = [a for a in args if a is not type(None)]
        hint = inner[0] if len(inner) == 1 else Any
        origin, args = typing.get_origin(hint), typing.get_args(hint)
    if hint is bool:
        return "bool"
    if hint is int:
        return "int"
    if hint is float:
        return "float"
    if hint is str:
        return "text"
    if origin is list:
        item = args[0] if args else Any
        return {int: "ints", float: "floats", str: "strs"}.get(item, "json")
    return "json"


def fields(cls: Any) -> list[dict[str, Any]]:
    """A job's parameters as form fields: name, label, type (bool, int, float, text,
    ints, floats, strs, lines, json, choice), the default, the choices."""
    names = labels()
    hints = typing.get_type_hints(cls)
    default = cls()
    out = []
    for f in dataclasses.fields(cls):
        if f.name in HIDDEN:
            continue
        kind = _kind_of(hints[f.name])
        value = getattr(default, f.name)
        if f.name in FRAME_LINES:
            kind = "lines"
        elif f.name in JSON_LISTS:
            kind = "json"
        elif f.name == "filters":
            kind = "strs"
        elif f.name in CHOICES:
            kind = "choice"
        out.append({"name": f.name, "label": names.get(f.name, f.name), "type": kind,
                    "default": value, "choices": CHOICES.get(f.name, ())})
    return out


def tool_forms(kinds: tuple[str, ...] = TOOL_ORDER) -> list[dict[str, Any]]:
    """The forms of the jobs `kinds`: kind, title, text, fields, transmits, configures."""
    from ...can.jobs import job_kinds
    known = job_kinds()
    text = titles()
    out = []
    for kind in kinds:
        cls = known.get(kind)
        if cls is None or cls.Params is None:
            continue
        title, what = text.get(kind, (kind, ""))
        out.append({"kind": kind, "title": title, "text": what, "fields": fields(cls.Params),
                    "transmits": cls.transmits, "configures": cls.configures})
    return out
