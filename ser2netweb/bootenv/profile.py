"""A bootloader environment profile as JSON: what an apply writes, and how it reaches the
board. Kept in config.json's "bootenv" section (section.py) under its name:

    {"type": "uboot",                       # or "custom" (templates below)
     "description": "",
     "vars": {"bootdelay": "3", "ipaddr": "{ipaddr}", "serverip": "192.168.1.1",
              "bootcmd": "run distro_bootcmd"},   # in order; "" deletes the variable
     "params": [{"name": "ipaddr", "kind": "ipv4", "label": "IP address"}],
     "options": {...},                      # OPTIONS (defaults filled in)
     "custom": {...},                       # type custom: CUSTOM (templates)
     "credentials": {"stop_string": "", "login_password": "", "webhook_url": "",
                     "webhook_off_url": "", "webhook_on_url": "",
                     "webhook_header": ""}} # secret: never shown (REDACTED when set)

Parameters: {name} in a value is replaced by the value given when it runs
(sequences.model's kinds: text, integer, ipv4, mac, hex, choice; a default; a full-match
pattern). A U-Boot variable reference ${name} is no parameter, nor is {name} when no
parameter has that name: both stay as they are; {{name}} is the text {name} (a snapshot
or a text saved as a profile is written so: its braces are no parameters). A text or a
file applied as it is has no parameters at all. The reset command takes none; the reset
webhook's URLs (their path and query, never their scheme or host) and bodies take the
mapping's default environment's values (an admin's), URL-encoded in a URL, JSON strings in
a JSON body (whose parameters must be inside its strings), URL-encoded in another body.
A webhook reset is one request (reset.webhook_mode "single": webhook_url, webhook_method,
webhook_body) or two (two_step: a power-off request — webhook_off_url, off_method,
off_body —, off_s seconds, then a power-on request — webhook_on_url, on_method, on_body),
sent through the reset queue (resetq.py).

The credentials are the profile's secrets — the keyed autoboot stop string
(AUTOBOOT_KEYED), the Linux login's password (method C), the reset webhooks' URLs and an
extra header line (a token): views and exports show REDACTED for a set one, and the change
history masks the whole "credentials" object (its name says it holds secrets). A change
that sends REDACTED (or leaves one out) keeps the stored value, "" clears it. What the
board receives is recorded in the job's transcript as it was sent (not masked).

Since 3.8.0 (#251) a board's connection settings — the options in BOARD_OPTIONS, the
custom templates and the credentials — are the mapping's (board.py: bootenv.boards),
not the profile's: a profile is what an apply writes (its variables,
parameters and the options in PROFILE_ONLY). A profile keeps the board fields it has in
config.json (an earlier release reads them after a downgrade) and may still be given
them, but nothing uses them any more ("legacy": board.legacy_board).

Everything here is pure: parse_profile raises SequenceError(path, message), as the
sequences' model does.
"""
from __future__ import annotations

import copy
import json
import re
import urllib.parse
from typing import Any, Callable, Optional

from ..i18n import _
from ..sequences.model import Param, SequenceError, check_value, parse_param
from . import envtext
from .escape import LINE_MAX_DEFAULT, MAX_ARGS_DEFAULT, QUOTES

REDACTED = "********"   # (config.REDACTED; not imported: config.py imports this package)
BOARD_TMP = "/tmp"  # noqa: S108 - a folder on the board (method C's script), not here
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TYPES = ("uboot", "custom")
METHODS = ("auto", "A", "B", "C")
MODES = ("merge", "exact", "factory")
RESETS = ("none", "command", "dtr", "rts", "webhook")
WEBHOOK_MODES = ("single", "two_step")   # one request, or power off, a wait, power on
WEBHOOK_METHODS = ("POST", "GET", "PUT")
OFF_S_DEFAULT = 5.0                      # a two-step reset: the board's time without power
OFF_S_MAX = 300.0
STOP_KEYS = ("space", "enter", "ctrl-c", "text")
CREDENTIALS = ("stop_string", "login_password", "webhook_url", "webhook_off_url",
               "webhook_on_url", "webhook_header")
HOOK_URLS = ("webhook_url", "webhook_off_url", "webhook_on_url")
PROFILES_MAX = 200
PARAMS_MAX = 32
DESCRIPTION_MAX = 500
TEMPLATE_MAX = 512
LIST_MAX = 64
SECRET_MAX = 1024
DEFAULT_PROTECTED = ["ethaddr", "eth*addr", "serial#"]
# set by U-Boot while it runs, not by anyone's environment: left out of differences and
# never deleted by an exact apply
DEFAULT_VOLATILE = ["ver", "stdin", "stdout", "stderr", "filesize", "fileaddr",
                    "fdtcontroladdr", "ethact"]
AUTOBOOT_DEFAULT = (r"(?i)(hit any key to stop autoboot|press \S{1,20} to (stop|abort)|"
                    r"autoboot in \d+ seconds|stop autoboot)")
OPTIONS: dict[str, Any] = {
    "method": "auto",           # METHODS
    "ram_addr": "${loadaddr}",  # method A's RAM address: hex, or ${variable}
    "protected": DEFAULT_PROTECTED,
    "volatile": DEFAULT_VOLATILE,
    "prompt": "",               # the bootloader's prompt ("": learnt)
    "char_delay_ms": 0,
    "line_delay_ms": 0,
    "echo": True,               # echo check of each setenv line
    "line_max": LINE_MAX_DEFAULT,
    "max_args": MAX_ARGS_DEFAULT,
    "timeout_s": 10,            # a command's answer
    "save": True,               # saveenv at the end
    "reboot_verify": False,     # reset, read it again and compare
    "autoboot": {"regex": AUTOBOOT_DEFAULT, "key": "space", "timeout_s": 30},
    "reset": {"method": "none", "command": "reset", "active": True, "pulse_ms": 200,
              "webhook_mode": "single", "webhook_method": "POST", "webhook_body": "",
              "off_method": "POST", "off_body": "", "on_method": "POST", "on_body": "",
              "off_s": OFF_S_DEFAULT, "settle_s": 0},
    "linux": {"user": "root", "shell_prompt": "", "sudo": False,
              "fw_printenv": "fw_printenv", "fw_setenv": "fw_setenv", "tmp_dir": BOARD_TMP},
}
# the options that are the board's (a mapping's, board.py) and those that stay the
# profile's (how an apply writes)
BOARD_OPTIONS = ("prompt", "char_delay_ms", "line_delay_ms", "echo", "line_max", "max_args",
                 "timeout_s", "autoboot", "reset", "linux")
PROFILE_ONLY = ("method", "ram_addr", "protected", "volatile", "save", "reboot_verify")
CUSTOM: dict[str, Any] = {
    "set": "setenv {name} {value}",
    "delete": "setenv {name}",
    "save": "saveenv",
    "read": "printenv",
    "read_regex": r"^(?P<name>[^=\s]+)=(?P<value>.*)$",
    "factory": "",
    "quote": "single",
    "errors": [],
}
_PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]{0,31})\}\}|"
                          r"(?<!\$)\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
_HEX_ADDR = re.compile(r"(0x)?[0-9A-Fa-f]{1,16}")
_VAR_ADDR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def default_options() -> dict[str, Any]:
    return copy.deepcopy(OPTIONS)


# ------------------------------------------------------------------ reading JSON
def _obj(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SequenceError(path, _("must be a JSON object"))
    return value


def _keys(d: dict[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise SequenceError(path, _("unknown fields: {0}").format(", ".join(unknown)))


def _text(d: dict[str, Any], key: str, path: str, default: str, limit: int = TEMPLATE_MAX,
          control: bool = False) -> str:
    value = d.get(key, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise SequenceError(f"{path}{key}", _("must be text"))
    if len(value) > limit:
        raise SequenceError(f"{path}{key}", _("is longer than {0} characters").format(limit))
    if not control and _CONTROL.search(value):
        raise SequenceError(f"{path}{key}", _("can't hold control characters (line breaks, "
                                              "tabs, ...)"))
    return value


def _num(d: dict[str, Any], key: str, path: str, default: float, low: float,
         high: float) -> Any:
    value = d.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
            or not low <= value <= high:
        raise SequenceError(f"{path}{key}", _("must be a number from {0} to {1}").format(
            f"{low:g}", f"{high:g}"))
    return value


def _flag(d: dict[str, Any], key: str, path: str, default: bool) -> bool:
    value = d.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise SequenceError(f"{path}{key}", _("must be true or false"))
    return value


def _choice(d: dict[str, Any], key: str, path: str, default: str, choices: tuple) -> str:
    value = d.get(key, default)
    if value is None or value == "":
        return default
    if value not in choices:
        raise SequenceError(f"{path}{key}", _("must be one of {0}").format(", ".join(choices)))
    return str(value)


def _names(d: dict[str, Any], key: str, path: str, default: list[str]) -> list[str]:
    value = d.get(key, default)
    if value is None:
        return list(default)
    if not isinstance(value, list) or len(value) > LIST_MAX or not all(
            isinstance(v, str) and 0 < len(v) <= envtext.NAME_MAX and not _CONTROL.search(v)
            and "=" not in v and " " not in v for v in value):
        raise SequenceError(f"{path}{key}", _("must be a list of at most {0} variable names "
                                              "(* matches any characters)").format(LIST_MAX))
    return list(dict.fromkeys(value))


def ram_addr_ok(value: str) -> bool:
    """A RAM address as an admin writes it: hex (0x optional) or ${variable}."""
    return bool(_HEX_ADDR.fullmatch(value) or _VAR_ADDR.fullmatch(value))


def parse_options(raw: Any, path: str = "options") -> dict[str, Any]:
    d = _obj(raw if raw is not None else {}, path)
    p = path + "."
    _keys(d, set(OPTIONS), path)
    o = default_options()
    o["method"] = _choice(d, "method", p, "auto", METHODS)
    o["ram_addr"] = _text(d, "ram_addr", p, OPTIONS["ram_addr"], 64).strip() or "${loadaddr}"
    if not ram_addr_ok(o["ram_addr"]):
        raise SequenceError(f"{p}ram_addr", _("must be a hex address (such as 0x82000000) or "
                                              "a variable (such as ${loadaddr})"))
    o["protected"] = _names(d, "protected", p, DEFAULT_PROTECTED)
    o["volatile"] = _names(d, "volatile", p, DEFAULT_VOLATILE)
    o["prompt"] = _text(d, "prompt", p, "", 64)
    o["char_delay_ms"] = _num(d, "char_delay_ms", p, 0, 0, 1000)
    o["line_delay_ms"] = _num(d, "line_delay_ms", p, 0, 0, 10000)
    o["echo"] = _flag(d, "echo", p, True)
    o["line_max"] = int(_num(d, "line_max", p, LINE_MAX_DEFAULT, 32, 65536))
    o["max_args"] = int(_num(d, "max_args", p, MAX_ARGS_DEFAULT, 4, 1024))
    o["timeout_s"] = _num(d, "timeout_s", p, 10, 1, 600)
    o["save"] = _flag(d, "save", p, True)
    o["reboot_verify"] = _flag(d, "reboot_verify", p, False)
    a = _obj(d.get("autoboot") or {}, f"{p}autoboot")
    _keys(a, set(OPTIONS["autoboot"]), f"{p}autoboot")
    # (an admin's regex: compiled and tried in the regex worker when the profile is saved,
    # service.probe_profile; never compiled in the server)
    regex = _text(a, "regex", f"{p}autoboot.", AUTOBOOT_DEFAULT, 500) or AUTOBOOT_DEFAULT
    o["autoboot"] = {"regex": regex,
                     "key": _choice(a, "key", f"{p}autoboot.", "space", STOP_KEYS),
                     "timeout_s": _num(a, "timeout_s", f"{p}autoboot.", 30, 1, 600)}
    r = _obj(d.get("reset") or {}, f"{p}reset")
    _keys(r, set(OPTIONS["reset"]), f"{p}reset")
    rp = f"{p}reset."
    o["reset"] = {"method": _choice(r, "method", rp, "none", RESETS),
                  "command": _command(r, rp),
                  "active": _flag(r, "active", rp, True),
                  "pulse_ms": int(_num(r, "pulse_ms", rp, 200, 10, 10000)),
                  "webhook_mode": _choice(r, "webhook_mode", rp, "single", WEBHOOK_MODES),
                  "webhook_method": _choice(r, "webhook_method", rp, "POST",
                                            WEBHOOK_METHODS),
                  "webhook_body": _text(r, "webhook_body", rp, "", 2000),
                  "off_method": _choice(r, "off_method", rp, "POST", WEBHOOK_METHODS),
                  "off_body": _text(r, "off_body", rp, "", 2000),
                  "on_method": _choice(r, "on_method", rp, "POST", WEBHOOK_METHODS),
                  "on_body": _text(r, "on_body", rp, "", 2000),
                  "off_s": _num(r, "off_s", rp, OFF_S_DEFAULT, 0, OFF_S_MAX),
                  "settle_s": _num(r, "settle_s", rp, 0, 0, 120)}
    for key in ("webhook_body", "off_body", "on_body"):
        body = o["reset"][key]
        if body.lstrip()[:1] in ("{", "["):
            try:
                json.loads(body)
            except ValueError:
                raise SequenceError(f"{rp}{key}", _(
                    "a JSON body must be valid JSON, its parameters inside its strings (such "
                    "as \"{0}\")").format("{outlet}")) from None
    lx = _obj(d.get("linux") or {}, f"{p}linux")
    _keys(lx, set(OPTIONS["linux"]), f"{p}linux")
    lp = f"{p}linux."
    o["linux"] = {"user": _text(lx, "user", lp, "root", 64),
                  "shell_prompt": _text(lx, "shell_prompt", lp, "", 64),
                  "sudo": _flag(lx, "sudo", lp, False),
                  "fw_printenv": _text(lx, "fw_printenv", lp, "fw_printenv", 200)
                  or "fw_printenv",
                  "fw_setenv": _text(lx, "fw_setenv", lp, "fw_setenv", 200) or "fw_setenv",
                  "tmp_dir": _text(lx, "tmp_dir", lp, BOARD_TMP, 200) or BOARD_TMP}
    if not o["linux"]["tmp_dir"].startswith("/") or "'" in o["linux"]["tmp_dir"] \
            or " " in o["linux"]["tmp_dir"]:
        raise SequenceError(f"{lp}tmp_dir", _("must be an absolute path without blanks or "
                                              "quotes"))
    return o


def _command(r: dict[str, Any], path: str) -> str:
    """The reset command typed at the prompt: an admin's fixed text (no parameter: an
    operator's value never becomes part of a command line)."""
    command = _text(r, "command", path, "reset", 200) or "reset"
    if placeholders(command) or any(c in command for c in "'\"`$;|&<>\\"):
        raise SequenceError(f"{path}command", _("must be a plain command without parameters, "
                                                "quotes or ; $ | & < > (such as reset or "
                                                "reboot)"))
    return command


def parse_custom(raw: Any, path: str = "custom") -> dict[str, Any]:
    d = _obj(raw if raw is not None else {}, path)
    p = path + "."
    _keys(d, set(CUSTOM), path)
    c = copy.deepcopy(CUSTOM)
    for key in ("set", "delete", "save", "read", "factory"):
        c[key] = _text(d, key, p, CUSTOM[key])
    if "{name}" not in c["set"] or "{value}" not in c["set"]:
        raise SequenceError(f"{p}set", _("needs {0} and {1}").format("{name}", "{value}"))
    if c["delete"] and "{name}" not in c["delete"]:
        raise SequenceError(f"{p}delete", _("needs {0}").format("{name}"))
    if not c["read"]:
        raise SequenceError(f"{p}read", _("needs the command that prints the variables"))
    c["read_regex"] = _text(d, "read_regex", p, CUSTOM["read_regex"], 500)
    if "(?P<name>" not in c["read_regex"] or "(?P<value>" not in c["read_regex"]:
        raise SequenceError(f"{p}read_regex", _("needs the groups (?P<name>...) and "
                                                "(?P<value>...)"))
    c["quote"] = _choice(d, "quote", p, "single", QUOTES)
    errors = d.get("errors") or []
    if not isinstance(errors, list) or len(errors) > 16 or not all(
            isinstance(e, str) and 0 < len(e) <= 200 for e in errors):
        raise SequenceError(f"{p}errors", _("must be a list of at most {0} texts").format(16))
    c["errors"] = list(errors)
    return c


def parse_vars(raw: Any, path: str = "vars") -> dict[str, str]:
    """The variables: {"name": "value", ...} (or a list of {"name", "value"})."""
    if isinstance(raw, list):
        items = []
        for i, item in enumerate(raw):
            d = _obj(item, f"{path}[{i}]")
            items.append((d.get("name"), d.get("value", "")))
    elif isinstance(raw, dict):
        items = list(raw.items())
    elif raw is None:
        items = []
    else:
        raise SequenceError(path, _("must be an object of variables (name: value)"))
    if len(items) > envtext.VARS_MAX:
        raise SequenceError(path, _("at most {0} are allowed").format(envtext.VARS_MAX))
    out: dict[str, str] = {}
    for name, value in items:
        if not envtext.safe_name(name):
            raise SequenceError(f"{path}.{str(name)[:40]}", _(
                "is no variable name that can be written: 1 to {0} letters, digits or "
                "_ . : / + @ % , # -, not starting with - or #").format(envtext.NAME_MAX))
        if not isinstance(value, str):
            raise SequenceError(f"{path}.{name}", _("must be text"))
        if len(value) > envtext.VALUE_MAX:
            raise SequenceError(f"{path}.{name}", _("is longer than {0} characters").format(
                envtext.VALUE_MAX))
        if "\n" in value or "\r" in value:
            raise SequenceError(f"{path}.{name}", _("holds a line break: a value of several "
                                                    "lines can't be written through the "
                                                    "console"))
        if envtext.has_control(value):
            raise SequenceError(f"{path}.{name}", _("holds a control character (Ctrl-C, Esc, "
                                                    "...), which is never sent to a board"))
        out[str(name)] = value
    return out


def url_fault(url: str) -> str:
    """Why no request can be sent to a webhook's URL ("" when one can), never with a part of
    it (it is a secret): "syntax", "host" (none, or a parameter in it) or "userinfo"
    (user:password@: it belongs in the header line)."""
    try:
        parts = urllib.parse.urlsplit(url)
        if "@" in parts.netloc:
            return "userinfo"
        if "{" in parts.netloc or "}" in parts.netloc or not parts.hostname:
            return "host"
        _port = parts.port   # (ValueError: no number, out of range)
    except ValueError:
        return "syntax"
    return "syntax" if re.search(r"[\x00-\x20\x7f]", parts.netloc) else ""


def header_ok(line: str) -> bool:
    """Can the webhook's header line be sent as it is (a name, a colon, a Latin-1 value)?"""
    name, sep, value = line.partition(":")
    try:
        value.encode("latin-1")
        name.encode("ascii")
    except UnicodeError:
        return False
    return bool(sep and name.strip())


def parse_credentials(raw: Any, old: Optional[dict[str, str]],
                      path: str = "credentials") -> dict[str, str]:
    """The secrets: REDACTED (or left out) keeps the stored one, "" clears it. Whether a
    request can be sent to a URL is checked for a new one only: a stored one still loads
    (its reset is refused before anything is sent: resetq.build)."""
    d = _obj(raw if raw is not None else {}, path)
    _keys(d, set(CREDENTIALS), path)
    old = old or {}
    out = {}
    for key in CREDENTIALS:
        value = d.get(key, REDACTED)
        if value is None or value == REDACTED:
            value = old.get(key, "")
        if not isinstance(value, str) or len(value) > SECRET_MAX or "\n" in value \
                or "\r" in value:
            raise SequenceError(f"{path}.{key}", _("must be text of at most {0} characters "
                                                   "on one line").format(SECRET_MAX))
        out[key] = value
    for key in HOOK_URLS:
        if out[key] and not re.match(r"https?://", out[key], re.I):
            raise SequenceError(f"{path}.{key}", _("must be an http:// or https:// URL"))
        if out[key]:
            new = out[key] != old.get(key)
            fault = url_fault(out[key])
            try:
                netloc = urllib.parse.urlsplit(out[key]).netloc
            except ValueError:   # (its text may show the URL: a secret)
                fault, new, netloc = "syntax", True, "?"
            if "{" in netloc or "}" in netloc or not netloc or (new and fault == "host"):
                raise SequenceError(f"{path}.{key}", _(
                    "needs a fixed host: parameters can only be in its path or query"))
            if new and fault == "userinfo":
                raise SequenceError(f"{path}.{key}", _(
                    "can't hold a user name and password (user:password@): put them in the "
                    "header line, as “Authorization: Basic …”"))
            if new and fault:
                raise SequenceError(f"{path}.{key}", _(
                    "is not a URL a request can be sent to (check its host and port)"))
    if out["webhook_header"] and (":" not in out["webhook_header"] or (
            out["webhook_header"] != old.get("webhook_header")
            and not header_ok(out["webhook_header"]))):
        raise SequenceError(f"{path}.webhook_header", _("must be a header line such as "
                                                        "“Authorization: Bearer …”"))
    return out


def parse_profile(raw: Any, old: Optional[dict[str, Any]] = None,
                  path: str = "") -> tuple[dict[str, Any], list[str]]:
    """A profile from its JSON (module docstring), its stored form and warnings; `old`:
    the stored profile it replaces (its secrets are kept where REDACTED is sent).
    "text" instead of "vars": an environment's text (envtext.parse). Raises
    SequenceError."""
    d = _obj(raw, path or "profile")
    p = f"{path}." if path else ""
    _keys(d, {"name", "type", "description", "vars", "text", "format", "params", "options",
              "custom", "credentials"}, path or "profile")
    kind = _choice(d, "type", p, "uboot", TYPES)
    warnings: list[str] = []
    if "text" in d and d.get("vars") is None:
        text = d.get("text")
        if not isinstance(text, str) or len(text.encode("utf-8", "replace")) > \
                envtext.TEXT_MAX_BYTES:
            raise SequenceError(f"{p}text", _("must be an environment's text of at most "
                                              "{0} KiB").format(envtext.TEXT_MAX_BYTES // 1024))
        fmt = d.get("format")   # (not given: U-Boot's printenv when it ends with its size)
        env = envtext.parse(text, fmt if fmt in ("export", "printenv")
                            else envtext.guess_format(text))
        if env.multiline:
            raise SequenceError(f"{p}text", _("{0} has a value of several lines, which "
                                              "can't be written through the console").format(
                ", ".join(sorted(env.multiline)[:5])))
        warnings += env.notes
        vars_ = parse_vars(env.vars, f"{p}vars")
    else:
        vars_ = parse_vars(d.get("vars"), f"{p}vars")
    params_raw = d.get("params") or []
    if not isinstance(params_raw, list) or len(params_raw) > PARAMS_MAX:
        raise SequenceError(f"{p}params", _("at most {0} are allowed").format(PARAMS_MAX))
    params = [parse_param(x, f"{p}params[{i}]") for i, x in enumerate(params_raw)]
    if len({x.name for x in params}) != len(params):
        raise SequenceError(f"{p}params", _("two parameters have the same name"))
    out: dict[str, Any] = {"type": kind,
                           "description": _text(d, "description", p, "", DESCRIPTION_MAX),
           "vars": vars_, "params": [x.to_dict() for x in params],
           "options": parse_options(d.get("options"), f"{p}options"),
           "credentials": parse_credentials(d.get("credentials"), credentials_of(old or {}),
                                            f"{p}credentials")}
    if kind == "custom":
        out["custom"] = parse_custom(d.get("custom"), f"{p}custom")
    elif d.get("custom") not in (None, {}):
        raise SequenceError(f"{p}custom", _("only a custom profile has templates"))
    names = {x.name for x in params}
    used: set[str] = set()
    for value in list(vars_.values()) + _templates(out):
        used |= placeholders(value)
    unused = names - used
    if unused:
        warnings.append(f"parameters not used in any value: {', '.join(sorted(unused))}")
    check_webhook(out["options"], out["credentials"], p)
    if out["options"]["method"] == "C" and kind == "custom":
        raise SequenceError(f"{p}options.method", _("a custom profile writes with its "
                                                    "templates (method B)"))
    return out, warnings


def check_webhook(options: dict[str, Any], credentials: dict[str, str], p: str) -> None:
    """A webhook reset without its URLs could not run (`p`: the path's prefix, "" or
    "name."). Raises SequenceError."""
    reset = options["reset"]
    if reset["method"] == "webhook":
        needed = (("webhook_off_url", "webhook_on_url") if reset["webhook_mode"] == "two_step"
                  else ("webhook_url",))
        for key in needed:
            if not credentials.get(key):
                raise SequenceError(f"{p}credentials.{key}", _(
                    "is needed for this webhook reset"))


def _templates(profile: dict[str, Any]) -> list[str]:
    o = profile.get("options") or {}
    r = o.get("reset") or {}
    c = credentials_of(profile)
    return [r.get("command", ""), r.get("webhook_body", ""), r.get("off_body", ""),
            r.get("on_body", ""), *(c.get(k, "") for k in HOOK_URLS)]


# ------------------------------------------------------------------ parameters
def placeholders(text: str) -> set[str]:
    """The parameter names {name} in `text` (not U-Boot's ${name}, not {{name}})."""
    return {m.group(2) for m in _PLACEHOLDER.finditer(text or "") if m.group(2)}


def _fill(text: str, values: dict[str, str], quote: Callable[[str], str],
          strict: bool = False) -> str:
    def one(m: re.Match[str]) -> str:
        if m.group(1):
            return "{" + m.group(1) + "}"
        name = m.group(2)
        if name in values:
            return quote(values[name])
        if strict:
            raise LookupError(f"{{{name}}} has no value (an admin sets it in the mapping's "
                              "default environment)")
        return m.group(0)
    return _PLACEHOLDER.sub(one, text)


def substitute(text: str, values: dict[str, str]) -> str:
    """`text` with each {name} of a parameter in `values` replaced (others left) and
    {{name}} written {name}."""
    return _fill(text, values, lambda v: v)


def literal(text: str) -> str:
    """`text` as a profile's value that means exactly it: {name} written {{name}}."""
    return re.sub(r"(?<!\$)\{([A-Za-z_][A-Za-z0-9_]{0,31})\}", r"{{\1}}", text)


def webhook_url(url: str, values: dict[str, str]) -> str:
    """The reset webhook's URL with its parameters URL-encoded (its scheme and host have
    none: parse_credentials) and, as a browser does, the blanks and other characters of its
    path and query that no request line carries. Raises LookupError (a parameter without a
    value), ValueError (no request can be sent to it: why, without the URL's text)."""
    fault = url_fault(url)
    if fault:
        raise ValueError({
            "host": "parameters can't be in the URL's scheme or host",
            "userinfo": "its URL holds a user name and password (user:password@), which are "
                        "not sent: an admin puts them in the header line (Authorization: "
                        "Basic ...)"}.get(fault, "no request can be sent to its URL (its host "
                                                 "or port is not valid)"))
    url = _fill(url, values, lambda v: urllib.parse.quote(v, safe=""), strict=True).strip()
    m = re.match(r"[^:/?#]*://[^/?#]*", url)
    at = m.end() if m else 0
    return url[:at] + re.sub(r"[^!-~]", lambda c: urllib.parse.quote(c.group(0), safe=""),
                             url[at:])


def webhook_body(body: str, values: dict[str, str]) -> str:
    """The reset webhook's body with its parameters: in a JSON body (it starts with { or
    [) only inside its strings, each written as JSON (the body's structure stays the
    admin's); in another body URL-encoded. Raises LookupError, ValueError."""
    if body.lstrip()[:1] in ("{", "["):
        data = json.loads(body)

        def walk(x: Any) -> Any:
            if isinstance(x, str):
                return _fill(x, values, lambda v: v, strict=True)
            if isinstance(x, list):
                return [walk(v) for v in x]
            if isinstance(x, dict):
                return {k: walk(v) for k, v in x.items()}
            return x
        return json.dumps(walk(data), ensure_ascii=False)
    return _fill(body, values, lambda v: urllib.parse.quote_plus(v), strict=True)


def params_of(profile: dict[str, Any]) -> list[Param]:
    return [parse_param(x, f"params[{i}]") for i, x in enumerate(profile.get("params") or [])]


def resolve_values(profile: dict[str, Any], given: Any, path: str = "values",
                   partial: bool = False, params: Optional[list[Param]] = None
                   ) -> dict[str, str]:
    """The values of a run: `given` checked (sequences.model.check_value), a missing one
    from its default. `partial`: a missing value without a default is left out (a diff
    that shows {name} as it is). `params`: the profile's, already read (many rows). Raises
    SequenceError."""
    if given is None:
        given = {}
    if not isinstance(given, dict):
        raise SequenceError(path, _("must be an object of parameter values"))
    params = params_of(profile) if params is None else params
    known = {x.name for x in params}
    unknown = sorted(set(given) - known)
    if unknown:
        raise SequenceError(path, _("not a parameter of this profile: {0}").format(
            ", ".join(unknown)))
    out: dict[str, str] = {}
    for x in params:
        value = given.get(x.name)
        if value is None or value == "":
            if not x.default:
                if partial:
                    continue
                raise SequenceError(f"{path}.{x.name}", _("needs a value"))
            value = x.default
        out[x.name] = check_value(x, value, f"{path}.{x.name}")
    return out


def resolved_vars(profile: dict[str, Any], values: dict[str, str]) -> dict[str, str]:
    """The profile's variables with the values filled in."""
    return {k: substitute(v, values) for k, v in (profile.get("vars") or {}).items()}


# ------------------------------------------------------------------ views
def view(profile: dict[str, Any], name: str) -> dict[str, Any]:
    """The profile as pages and the REST API show it: the credentials REDACTED when set."""
    out = copy.deepcopy(profile)
    out["name"] = name
    out["credentials"] = {k: (REDACTED if v else "")
                          for k, v in credentials_of(profile).items()}
    return out


def credentials_of(profile: dict[str, Any]) -> dict[str, str]:
    """The profile's secrets as stored (none when they are no object: a hand edit)."""
    given = profile.get("credentials")
    return dict(given) if isinstance(given, dict) else {}
