"""Form parsing and validation helpers for the HTML forms (mapping form, settings).

The mapping form is also rendered for a cluster peer's mapping (remote edit), so the
parsing here must tolerate a form from an older/newer node: absent fields fall back
to defaults (new mapping) or the stored values (edit, see _preserve_unmanaged_fields).
"""
from __future__ import annotations

import copy
import dataclasses
import difflib
import html.parser
import json
import math
import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, TypeAlias, TypeVar

from jinja2 import pass_environment

from ...config import (
    BREAK_MS, CONSOLE_REPLAY_KB, CONTENT_INTERVAL_DEFAULT_S, CONTENT_RULES_MAX, MODBUS_TIMEOUT_DEFAULT_S,
    POINT_HA_KEYS, REDACTED,
    ConfigError, FieldNote, LdapSettings, MappingConfig, ModbusPoint, OidcSettings,
    SerialSettings, canonical_device, identity_text, mapping_revision, unstorable_text,
    valid_mapping_id,
)
from ... import linesteps
from ...engine import netinfo, portlist, serial_io
from ...i18n import _, ngettext
from .. import oidc_auth

if TYPE_CHECKING:
    from jinja2 import Environment
    from starlette.requests import Request

    from ...state import AppState

# The fields of a posted form (common.read_form), or a dict of them
Form: TypeAlias = Mapping[str, str]
# a port list (portlist.snapshot)
Ports: TypeAlias = "list[dict[str, Any]]"


def _password_problem(pw: str, pw2: str) -> str | None:
    if len(pw) < 8:
        return _("Password must be at least 8 characters.")
    if pw != pw2:
        return _("Passwords do not match.")
    return None


def _ldap_from_form(form: Form, old: LdapSettings) -> LdapSettings:
    pw = form.get("ldap_bind_password", "")
    return LdapSettings.from_dict({
        "enabled": _checkbox(form, "ldap_enabled"),
        "server_uri": form.get("ldap_server_uri", "").strip(),
        "start_tls": _checkbox(form, "ldap_start_tls"),
        # a form without these (rendered before they existed) keeps the stored values
        "tls_verify": (not _checkbox(form, "ldap_tls_insecure")
                       if "ldap_tls_shown" in form else old.tls_verify),
        "ca_file": (form.get("ldap_ca_file", "").strip()
                    if "ldap_tls_shown" in form else old.ca_file),
        "user_dn_template": form.get("ldap_user_dn_template", "").strip(),
        "bind_dn": form.get("ldap_bind_dn", "").strip(),
        "bind_password": pw if pw else old.bind_password,   # blank => keep the stored one
        "user_search_base": form.get("ldap_user_search_base", "").strip(),
        "user_search_filter": form.get("ldap_user_search_filter", "").strip() or "(uid={username})",
        "group_attr": form.get("ldap_group_attr", "").strip() or "memberOf",
        "admin_group": form.get("ldap_admin_group", "").strip(),
        "operator_group": form.get("ldap_operator_group", "").strip(),
        "viewer_group": form.get("ldap_viewer_group", "").strip(),
        "default_role": form.get("ldap_default_role", "").strip(),
        # a form without the box (rendered before it existed) keeps the stored value
        "nested_groups": (_checkbox(form, "ldap_nested_groups")
                          if "ldap_nested_groups_shown" in form else old.nested_groups),
    })


OIDC_RULES_MAX = 50   # allowed domains, required claims


def _oidc_rules_problem(oidc: OidcSettings) -> str | None:
    """Why the allowed domains or required claims a form set can't be used, or None. (Checked
    when they are edited; at a sign-in, one that can't be used admits nobody.)"""
    for d in oidc.allowed_domains:
        if not oidc_auth.domain_name(d):
            return _("Allowed domains: {0} is not a domain name. If it has a letter such as ß, "
                     "enter it as registered (xn--…).").format(repr(d[:100]))
    for c in oidc.required_claims:
        if not oidc_auth.split_claim(c)[0] or len(c) > 1000:
            return _("Required claims: {0} is not “claim=value”.").format(repr(c[:100]))
    if max(len(oidc.allowed_domains), len(oidc.required_claims)) > OIDC_RULES_MAX:
        return _("At most {0} allowed domains and {0} required claims.").format(OIDC_RULES_MAX)
    return None


def _oidc_from_form(form: Form, old: OidcSettings) -> OidcSettings:
    sec = form.get("oidc_client_secret", "")
    # (a page opened before the upgrade has neither: they stay as stored)
    domains = old.allowed_domains if "oidc_allowed_domains" not in form else [
        oidc_auth.domain_name(d) or d for d in _split(form["oidc_allowed_domains"])]
    required = old.required_claims if "oidc_required_claims" not in form else [
        "=".join(oidc_auth.split_claim(c)) if oidc_auth.split_claim(c)[0] else c.strip()
        for c in form["oidc_required_claims"].splitlines() if c.strip()]
    return OidcSettings.from_dict({
        "enabled": _checkbox(form, "oidc_enabled"),
        "issuer": form.get("oidc_issuer", "").strip(),
        "client_id": form.get("oidc_client_id", "").strip(),
        "client_secret": sec if sec else old.client_secret,   # blank => keep stored
        "redirect_uri": form.get("oidc_redirect_uri", "").strip(),
        "scopes": form.get("oidc_scopes", "").strip() or "openid email profile",
        "username_claim": form.get("oidc_username_claim", "").strip() or "preferred_username",
        "groups_claim": form.get("oidc_groups_claim", "").strip() or "groups",
        "admin_group": form.get("oidc_admin_group", "").strip(),
        "operator_group": form.get("oidc_operator_group", "").strip(),
        "viewer_group": form.get("oidc_viewer_group", "").strip(),
        "default_role": form.get("oidc_default_role", "").strip(),
        "allowed_domains": list(dict.fromkeys(domains)),
        "required_claims": list(dict.fromkeys(required)),
    })


_USERNAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _username_problem(username: str) -> str | None:
    """A local account's name: ASCII letters, digits, '.', '_' or '-' (the setup and Users
    forms check the same in the browser: pattern). Names the characters it refuses — a
    phone keyboard can put in a Turkish İ unnoticed."""
    if not username:
        return _("Username is required.")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", username):
        rule = _("Username must be 1-32 characters: English letters (a-z, A-Z), digits, '.', "
                 "'_' or '-'.")
        bad = [c for c in dict.fromkeys(username) if c not in _USERNAME_CHARS]
        if bad:
            rule += " " + _("Not allowed: {0}").format(", ".join(repr(c) for c in bad))
        return rule
    return None


def _checkbox(form: Form, name: str) -> bool:
    return form.get(name) in ("on", "true", "1", "yes")


def _split(s: str) -> list:
    return [x for x in re.split(r"[\s,]+", s or "") if x]


def _field_label(name: str) -> str:
    """The mapping form's label of the number field `name`, for a message that names it."""
    if rule := re.fullmatch(r"opt_cr(\d+)_interval_s", name):
        return _("Content rule {0}: notify at most every (s)").format(int(rule.group(1)) + 1)
    side_b = name.startswith("serial_b_")
    key = name[len("serial_b_"):] if side_b else name.removeprefix("serial_")
    label = {
        "custom_baud": _("Baud rate"), "baudrate": _("Baud rate"), "bytesize": _("Data bits"),
        "stopbits": _("Stop bits"),
        "network_port": _("Listen port"), "network_remote_port": _("Remote port"),
        "network_connect_timeout_s": _("Connect timeout (s)"),
        "network_max_connections": _("Max connections"),
        "network_client_queue_max": _("Client buffer (chunks)"),
        "network_udp_peer_port": _("Reply to port"), "network_udp_peer_timeout_s": _("Peer timeout (s)"),
        "network_keepalive_idle_s": _("Keepalive idle (s)"),
        "network_keepalive_interval_s": _("Probe interval (s)"),
        "network_keepalive_count": _("Probe count"),
        "network_port_linger_s": _("Keep the port open after the last client (s)"),
        "network_failover_return_s": _("Back to the first target (s)"),
        "opt_idle_timeout_s": _("Idle timeout (s)"),
        "opt_max_connection_time_s": _("Max connection time (s)"),
        "opt_no_data_alarm_s": _("No-data alarm (s)"),
        "opt_break_ms": _("BREAK length (ms)"),
        "opt_console_replay_kb": _("Earlier output in the console (KB)"),
        "opt_pack_gap_ms": _("Packing gap (ms)"),
        "opt_pack_max_bytes": _("Packing frame size (bytes)"),
        "opt_poll_interval_s": _("Poll interval (s)"),
        "opt_modbus_response_timeout_s": _("Response timeout (s)"),
        "opt_modbus_cache_ms": _("Use an answer again for (ms)"),
        "opt_modbus_holdoff_s": _("Pause for a unit that doesn’t answer (s)"),
        "modbus_block_gap": _("Unused registers a block may span"),
        "opt_trace_max_mb": _("Trace file size (MB)"), "opt_trace_keep": _("Rotated trace files kept"),
        "mqtt_port": _("MQTT broker port"), "mqtt_qos": "QoS",
        "mqtt_session_expiry_s": _("MQTT session expiry"),
        "mqtt_message_expiry_s": _("MQTT message expiry"),
    }.get(key, key)
    return _("{0} (serial port B)").format(label) if side_b else label


def _num(form: Form, name: str, default: float, *, strict: bool,
         cast: Callable[[Any], float] = int) -> float:
    """The number in the form field `name` (`default` when the form doesn't have it).
    strict: one that isn't a number is refused with a message naming the field (not
    Python's "invalid literal for int() with base 10: ''"); else it reads as `default`."""
    v = form.get(name, default)
    try:
        n = cast(v)
        if isinstance(n, float) and not math.isfinite(n):
            raise ValueError(v)
        return n
    except (TypeError, ValueError):
        if not strict:
            return default
        raise ConfigError((_("{0}: enter a whole number.") if cast is int else
                           _("{0}: enter a number.")).format(_field_label(name))) from None


def _serial_dict(form: Form, prefix: str, strict: bool) -> dict:
    baud_field = prefix + "baudrate"
    baud = form.get(baud_field, "9600")
    if baud == "custom":
        baud_field, baud = prefix + "custom_baud", form.get(prefix + "custom_baud", "").strip()
    return {
        "port": form.get(prefix + "port", "").strip(),
        "baudrate": _num({baud_field: baud}, baud_field, 9600, strict=strict),
        "bytesize": _num(form, prefix + "bytesize", 8, strict=strict),
        "parity": form.get(prefix + "parity", "N"),
        "stopbits": _num(form, prefix + "stopbits", 1, strict=strict, cast=float),
        "flowcontrol": form.get(prefix + "flowcontrol", "none"),
        "rts_on_open": form.get(prefix + "rts_on_open", "keep"),
        "dtr_on_open": form.get(prefix + "dtr_on_open", "keep"),
        "exclusive": _checkbox(form, prefix + "exclusive"),
        "advanced": {
            "rs485_enabled": _checkbox(form, prefix + "rs485_enabled"),
            "rs485_delay_before_tx_ms": _num(form, prefix + "rs485_delay_before_tx_ms",
                                             0.0, strict=False, cast=float),
            "rs485_delay_after_tx_ms": _num(form, prefix + "rs485_delay_after_tx_ms",
                                            0.0, strict=False, cast=float),
            "rs485_rts_level_for_tx": _checkbox(form, prefix + "rs485_rts_level_for_tx"),
            **({"tiocexcl": _checkbox(form, prefix + "tiocexcl"),
                "respect_uucp_locks": _checkbox(form, prefix + "respect_uucp_locks")}
               if prefix + "port_lock_shown" in form else {}),
            **({"local_echo": form.get(prefix + "local_echo", "auto")}
               if prefix + "local_echo" in form else {}),
        },
    }


_RS485 = ("rs485_enabled", "rs485_delay_before_tx_ms", "rs485_delay_after_tx_ms",
          "rs485_rts_level_for_tx")
_SERIAL = tuple(f.name for f in dataclasses.fields(SerialSettings))

# Form fields that are not always posted: data-show-when hides AND disables a block,
# so the keepalive block isn't sent for UDP and the connect timeout only in client
# mode — and an older cluster peer's form (remote edit) doesn't know them at all. An
# absent field is left out of the parsed dict (defaults for a new mapping) and
# _preserve_unmanaged_fields keeps the stored values on edit, so switching mode back
# and forth or a mixed-version remote edit never silently resets them.
#   presence-marker form field -> (config section, attributes it governs)
# A marker must be in every form that has any of its attributes (an older one too):
# a form with the marker sets them all.
_OPTIONAL_FORM_FIELDS = {
    # serial↔serial only: the whole B side (a Serial ↔ Network mapping doesn't use it)
    "serial_b_port": ("serial_b", _SERIAL),
    # Serial ↔ Network only: what the network and MQTT sections always post (the MQTT
    # password: _preserve_unmanaged_fields)
    "network_mode": ("network", ("mode", "protocol", "read_only")),
    "mqtt_host": ("mqtt", ("enabled", "host", "port", "base_topic", "qos", "tls", "username")),
    # the USB-identity binding (see apply_usb_match); forms before 2.8.0 don't have it
    "serial_usb_match_shown": ("serial", ("match",)),
    "serial_b_usb_match_shown": ("serial_b", ("match",)),
    # in every form since 2.6.3
    "serial_rs485_delay_before_tx_ms": ("serial.advanced", _RS485),
    "serial_b_rs485_delay_before_tx_ms": ("serial_b.advanced", _RS485),
    # TCP server and UDP: where it listens
    "network_port": ("network", ("bind_ip", "port")),
    # TCP client: where it connects to
    "network_remote_host": ("network", ("remote_host", "remote_port")),
    # TCP server: who may connect
    "network_max_connections": ("network", ("max_connections", "kick_old_user",
                                            "priority_client_ips")),
    "network_allowed_client_ips": ("network", ("allowed_client_ips",)),   # + UDP
    # TCP (server and client)
    "network_tls_cert": ("network", ("tls", "tls_cert", "tls_key")),
    "network_keepalive_idle_s": ("network", ("tcp_keepalive", "keepalive_idle_s",
                                             "keepalive_interval_s", "keepalive_count")),
    "network_connect_timeout_s": ("network", ("connect_timeout_s",)),
    # connect-out TLS: the server certificate's CA file and pin
    "network_tls_ca": ("network", ("tls_ca",)),
    "network_tls_fingerprint": ("network", ("tls_fingerprint",)),
    # TLS listener: the CA file the clients' certificates must come from
    "network_tls_client_ca": ("network", ("tls_client_ca",)),
    "opt_max_connection_time_s": ("options", ("max_connection_time_s",)),
    # forms before 2.9.0 don't have the no-data alarm
    "opt_no_data_alarm_s": ("options", ("no_data_alarm_s", "no_data_reply_only")),
    "opt_trace_max_mb": ("options", ("trace_max_mb", "trace_keep")),
    # forms before 2.9 don't have it
    "opt_console_encoding": ("options", ("console_encoding",)),
    # forms before 3.13.0 don't have it
    "opt_break_ms": ("options", ("break_ms",)),
    "opt_console_replay_kb": ("options", ("console_replay_kb",)),
    # forms before 3.6.0 don't have the content rules (the marker's value: how many rows)
    "opt_content_rules_shown": ("options", ("content_rules",)),
    # forms before 3.13.0 don't have the line actions (the marker's value: how many rows)
    "opt_line_actions_shown": ("options", ("line_actions",)),
    "mqtt_payload_format": ("mqtt", ("payload_format", "sparkplug_group_id", "sparkplug_node_id")),
    # every node since 2.3.0 reads it, but forms before 2.9.0 have no input for it
    "mqtt_client_id": ("mqtt", ("client_id",)),
    # shown for Sparkplug B only (the field is its own marker)
    "mqtt_sparkplug_primary_host_id": ("mqtt", ("sparkplug_primary_host_id",)),
    # a checkbox (absent when unticked) shown for plain-format Modbus points only
    "mqtt_apply_retained_set_shown": ("mqtt", ("apply_retained_set",)),
    # serial lines (not a Modbus gateway): the line end, and writes from <base_topic>/tx
    "mqtt_line_end": ("mqtt", ("line_end",)),
    "mqtt_tx_shown": ("mqtt", ("tx_enabled",)),
    # not a Modbus gateway: the poll string (its checkbox is absent when unticked)
    "opt_poll_interval_s": ("options", ("poll_string", "poll_interval_s", "poll_with_clients")),
    "mqtt_unit_status_shown": ("mqtt", ("unit_status",)),
    # plain format: retained data (a checkbox shown for plain-format mappings) and the
    # Modbus value format (shown for plain-format points; the select is its own marker)
    "mqtt_retain_shown": ("mqtt", ("retain",)),
    "mqtt_value_format": ("mqtt", ("value_format",)),
    # plain format: Home Assistant's discovery (3.13; its points' keys: see
    # "modbus_point_ha_shown", _keep_point_options)
    "mqtt_ha_shown": ("mqtt", ("ha_discovery", "ha_prefix")),
    # the MQTT version (3.1: the select is its own marker) and MQTT 5's settings, shown
    # (and posted) for version 5 only: a clean start checkbox is absent when unticked
    "mqtt_protocol": ("mqtt", ("protocol",)),
    "mqtt_v5_shown": ("mqtt", ("clean_start", "session_expiry_s", "message_expiry_s")),
    # MQTT over TLS: CA file, client certificate (mutual TLS), host name check (2.9)
    "mqtt_ca_file": ("mqtt", ("ca_file", "client_cert", "client_key", "client_key_password",
                              "tls_check_hostname")),
    # not offered for a Modbus gateway, which has no per-client output buffer and can't
    # send a banner or act on a close-on string (bytes outside Modbus frames)
    "network_client_queue_max": ("network", ("client_queue_max",)),
    "opt_banner": ("options", ("banner",)),
    "opt_closeon": ("options", ("closeon",)),
    # a checkbox (absent when unticked) shown for RFC 2217 mappings only
    "opt_rfc2217_restore_on_disconnect_shown": ("options", ("rfc2217_restore_on_disconnect",)),
    # shown for RFC 2217 mappings only
    "opt_rfc2217_signature": ("options", ("rfc2217_signature",)),
    # a checkbox (absent when unticked) shown for TCP raw / telnet / RFC 2217 mappings only
    "network_disconnect_without_device_shown": ("network", ("disconnect_without_device",)),
    # Modbus gateways only (before 2.9 it was in config.json only, and every edit kept it)
    "opt_modbus_response_timeout_s": ("options", ("modbus_response_timeout_s",)),
    "opt_modbus_unit_map": ("options", ("modbus_unit_map",)),
    # ... and the ones forms before 3.13.0 don't have
    "opt_modbus_holdoff_s": ("options", ("modbus_holdoff_s",)),
    "opt_modbus_urgent": ("options", ("modbus_urgent",)),
    "opt_modbus_cache_ms": ("options", ("modbus_cache_ms",)),
    "opt_modbus_client_framing": ("options", ("modbus_client_framing",)),
    # UDP only: where the device's output goes
    "network_udp_peer_timeout_s": ("network", ("udp_peer_host", "udp_peer_port",
                                               "udp_peer_timeout_s")),
    "network_udp_targets_shown": ("network", ("udp_targets", "udp_broadcast")),
    # forms before 3.1.0 have none of these. Raw protocol: packing
    "opt_pack_gap_ms": ("options", ("pack_gap_ms", "pack_delimiter", "pack_max_bytes")),
    # TCP server and UDP (not a Modbus gateway): who may send to the device
    "network_writer_client_ips": ("network", ("writer_client_ips",)),
    # TCP server (not a Modbus gateway): the port only while a client is connected (a
    # checkbox, absent when unticked), and the pool
    "network_open_on_connect_shown": ("network", ("open_on_connect", "port_linger_s")),
    "network_pool": ("network", ("pool",)),
    # TCP client: more targets
    "network_remote_targets": ("network", ("remote_targets", "failover_return_s")),
    # the bind IP choice "All interfaces (IPv4 + IPv6)": an older node's form doesn't
    # offer it (_preserve_unmanaged_fields keeps it only while the bind IP is a wildcard)
    "network_dual_stack_shown": ("network", ("dual_stack",)),
    # checkboxes (absent when unticked) an older node's form doesn't have; a section with a
    # dot is a section of a section
    "serial_port_lock_shown": ("serial.advanced", ("tiocexcl", "respect_uucp_locks")),
    "serial_b_port_lock_shown": ("serial_b.advanced", ("tiocexcl", "respect_uucp_locks")),
    # forms before 3.13.0 don't have the adapter's echo (the select is its own marker)
    "serial_local_echo": ("serial.advanced", ("local_echo",)),
    "serial_b_local_echo": ("serial_b.advanced", ("local_echo",)),
    # Modbus gateways only (the points: see _keep_point_fields)
    "modbus_poll_interval_s": ("modbus_poll", ("interval_s",)),
    # the points' min / max / allowed / poll, word_order, bit and length (2.9), inside the
    # points JSON: a form without this marker (an older peer's, whose JSON can't carry them)
    # keeps each point's stored ones, by point name (see _keep_point_options)
    "modbus_point_options_shown": ("modbus_poll", ()),
    # block reads (2.9): a checkbox and the gap, shown for Modbus gateways
    "modbus_block_reads_shown": ("modbus_poll", ("block_reads", "block_gap")),
}
# the point options an older form drops (see "modbus_point_options_shown"), and what they
# apply to: one is kept only for a point it still fits (its type may have been changed)
_POINT_OPTIONS = {
    "min": lambda p: True, "max": lambda p: True, "allowed": lambda p: True,
    "poll": lambda p: True,
    "word_order": lambda p: p.dtype != "bool",
    "bit": lambda p: p.dtype == "bool" and p.fn in (3, 4),
    "length": lambda p: p.dtype == "string",
}
# ... and the ones a form from before 3.1 drops (see "modbus_point_safety_shown")
_POINT_OPTIONS_3_1 = {
    "pulse_ms": lambda p: p.fn == 1 and p.writable is True,
    "safe_value": lambda p: p.writable is True,
    "safe_after_s": lambda p: p.writable is True,
}


# ... and the ones a form from before 3.13 drops (see "modbus_point_ha_shown")
_POINT_OPTIONS_3_13 = {key: lambda p: True for key in POINT_HA_KEYS}


# Settings the mapping form doesn't have: an edit always keeps the stored values.
#   config section -> attributes
_UNMANAGED_FIELDS = {
    "serial.advanced": ("hangup_when_done", "nobreak"),
    "serial_b.advanced": ("hangup_when_done", "nobreak"),
    # (trace_until: a timed capture's end, set in the Trace panel)
    "options": ("openstr", "closestr", "trace_timestamp", "trace_until",
                "rfc2217_poll_modem_interval_s", "rfc2217_net_timeout_s"),
}

# One-line text inputs that can hold a stored value they can't show: a browser drops
# its line breaks (CR, LF) and turns a NUL into U+FFFD, so posted back unchanged it
# differs (close-on strings imported from a ser2netweb configuration have them; a packing
# delimiter or poll string set over the REST API, by an import or by hand can be or end in a
# real CR LF, which their boxes show escaped instead: text_shown).
#   form field -> (config section, attribute)
_TEXT_INPUTS = {
    "opt_banner": ("options", "banner"),
    "opt_closeon": ("options", "closeon"),
    "opt_pack_delimiter": ("options", "pack_delimiter"),
    "opt_poll_string": ("options", "poll_string"),
}

# What a form from before 2.8.0 (an older cluster node's) leaves out of each Modbus
# point, kept from the stored point of the same name (see _keep_point_fields).
_POINT_FIELDS_SINCE_2_8 = ("writable",)


def _section(mapping: object, path: str) -> Any:
    for name in path.split("."):
        mapping = getattr(mapping, name)
    return mapping


# The mapping form never shows the stored MQTT password: a form with this marker posts a
# blank field to keep it, and MQTT_PASSWORD_CLEAR to remove it. A form without the marker
# (an older node's remote-edit form, an open tab from before the upgrade, a script) sets
# the password it posts, as before.
MQTT_PASSWORD_WRITE_ONLY = "mqtt_password_write_only"  # noqa: S105 - a form field name
MQTT_PASSWORD_CLEAR = "mqtt_password_clear"  # noqa: S105 - a form field name


def mqtt_password_from_form(form: Form, stored: str) -> str:
    """The MQTT password a mapping form sets, given the stored one: the posted value, except
    that a write-only form's blank field keeps the stored password (or, with the remove box,
    clears it), and so does the REST API's REDACTED mask."""
    typed = form.get("mqtt_password", "")
    if typed == REDACTED:
        return stored
    if not typed and MQTT_PASSWORD_WRITE_ONLY in form:
        return "" if _checkbox(form, MQTT_PASSWORD_CLEAR) else stored
    return typed


def mqtt_password_view(stored: str, form: Form | None = None) -> dict:
    """What _mapping_form.html shows of the MQTT password: whether one is stored, never
    the password itself; re-drawn after an error, what was typed and the remove box."""
    return {"mqtt_password_stored": bool(stored),
            "mqtt_password_typed": form.get("mqtt_password", "") if form is not None else "",
            "mqtt_password_clear": form is not None and _checkbox(form, MQTT_PASSWORD_CLEAR)}


def _build_mapping_dict(form: Form, strict: bool) -> dict:
    bind = form.get("network_bind_ip", "") or "0.0.0.0"
    if bind == "custom":  # (left blank: refused, never every interface; shown again as it is)
        bind = form.get("network_bind_ip_custom", "").strip()
        if strict and not bind:
            raise ConfigError(_("Bind IP: enter the address to listen on, or choose one from "
                                "the list."))
    both = bind == netinfo.BOTH_FAMILIES  # every interface, IPv4 and IPv6
    network = {
        "mode": form.get("network_mode", "server"),
        "protocol": form.get("network_protocol", "raw"),
        "bind_ip": "0.0.0.0" if both else bind,
        "port": _num(form, "network_port", 4001, strict=strict),
        "remote_host": form.get("network_remote_host", "").strip(),
        "remote_port": (_num(form, "network_remote_port", 0, strict=strict)
                        if form.get("network_remote_port") else 0),
        "max_connections": _num(form, "network_max_connections", 1, strict=strict),
        "kick_old_user": _checkbox(form, "network_kick_old_user"),
        "read_only": _checkbox(form, "network_read_only"),
        "allowed_client_ips": _split(form.get("network_allowed_client_ips", "")),
        "priority_client_ips": _split(form.get("network_priority_client_ips", "")),
        "tls": _checkbox(form, "network_tls"),
        "tls_cert": form.get("network_tls_cert", "").strip(),
        "tls_key": form.get("network_tls_key", "").strip(),
        # never shown in the form: blank keeps the stored one (_preserve_unmanaged_fields)
        "tls_key_password": form.get("network_tls_key_password", ""),
    }
    if "network_keepalive_idle_s" in form:
        network.update(
            tcp_keepalive=_checkbox(form, "network_tcp_keepalive"),
            keepalive_idle_s=_num(form, "network_keepalive_idle_s", 60, strict=strict),
            keepalive_interval_s=_num(form, "network_keepalive_interval_s", 10, strict=strict),
            keepalive_count=_num(form, "network_keepalive_count", 3, strict=strict),
        )
    if "network_dual_stack_shown" in form:
        network["dual_stack"] = both
    if "network_disconnect_without_device_shown" in form:
        network["disconnect_without_device"] = _checkbox(form, "network_disconnect_without_device")
    for key in ("tls_ca", "tls_fingerprint", "tls_client_ca"):
        if f"network_{key}" in form:
            network[key] = form.get(f"network_{key}", "").strip()
    if "network_connect_timeout_s" in form:
        network["connect_timeout_s"] = _num(form, "network_connect_timeout_s", 10.0,
                                            strict=strict, cast=float)
    if "network_client_queue_max" in form:
        network["client_queue_max"] = _num(form, "network_client_queue_max", 2048, strict=strict)
    if "network_udp_peer_timeout_s" in form:
        network.update(
            udp_peer_host=form.get("network_udp_peer_host", "").strip(),
            udp_peer_port=(_num(form, "network_udp_peer_port", 0, strict=strict)
                           if form.get("network_udp_peer_port") else 0),
            udp_peer_timeout_s=(_num(form, "network_udp_peer_timeout_s", 0, strict=strict)
                                if form.get("network_udp_peer_timeout_s") else 0),
        )
    if "network_udp_targets_shown" in form:
        network.update(udp_targets=_split(form.get("network_udp_targets", "")),
                       udp_broadcast=_checkbox(form, "network_udp_broadcast"))
    if "network_writer_client_ips" in form:
        network["writer_client_ips"] = _split(form.get("network_writer_client_ips", ""))
    if "network_open_on_connect_shown" in form:
        network.update(
            open_on_connect=_checkbox(form, "network_open_on_connect"),
            port_linger_s=(_num(form, "network_port_linger_s", 2.0, strict=strict, cast=float)
                           if form.get("network_port_linger_s", "").strip() else 2.0))
    if "network_pool" in form:
        network["pool"] = form.get("network_pool", "").strip()
    if "network_remote_targets" in form:
        network.update(
            remote_targets=_split(form.get("network_remote_targets", "")),
            failover_return_s=(_num(form, "network_failover_return_s", 0, strict=strict)
                               if form.get("network_failover_return_s") else 0))
    options = {
        "idle_timeout_s": _num(form, "opt_idle_timeout_s", 0, strict=strict),
        "trace_both": form.get("opt_trace_both", "").strip(),
        "trace_hexdump": _checkbox(form, "opt_trace_hexdump"),
    }
    for key in ("banner", "closeon"):
        if f"opt_{key}" in form:
            options[key] = form.get(f"opt_{key}", "")
    if "opt_max_connection_time_s" in form:
        options["max_connection_time_s"] = _num(form, "opt_max_connection_time_s", 0,
                                                strict=strict)
    if "opt_trace_max_mb" in form:
        options["trace_max_mb"] = _num(form, "opt_trace_max_mb", 10.0, strict=strict, cast=float)
        options["trace_keep"] = _num(form, "opt_trace_keep", 3, strict=strict)
    if "opt_console_encoding" in form:
        options["console_encoding"] = form.get("opt_console_encoding", "").strip()
    if "opt_console_replay_kb" in form:
        options["console_replay_kb"] = _num(form, "opt_console_replay_kb", CONSOLE_REPLAY_KB,
                                            strict=strict)
    if "opt_break_ms" in form:
        options["break_ms"] = _num(form, "opt_break_ms", BREAK_MS, strict=strict)
    if "opt_no_data_alarm_s" in form:
        options["no_data_alarm_s"] = _num(form, "opt_no_data_alarm_s", 0, strict=strict)
        options["no_data_reply_only"] = _checkbox(form, "opt_no_data_reply_only")
    if "opt_rfc2217_restore_on_disconnect_shown" in form:
        options["rfc2217_restore_on_disconnect"] = _checkbox(
            form, "opt_rfc2217_restore_on_disconnect")
    if "opt_rfc2217_signature" in form:
        options["rfc2217_signature"] = form.get("opt_rfc2217_signature", "").strip()
    if "opt_poll_interval_s" in form:
        options.update(
            poll_string=form.get("opt_poll_string", ""),
            poll_interval_s=(_num(form, "opt_poll_interval_s", 0.0, strict=strict, cast=float)
                             if form.get("opt_poll_interval_s") else 0.0),
            poll_with_clients=_checkbox(form, "opt_poll_with_clients"))
    if "opt_pack_gap_ms" in form:
        options.update(
            pack_gap_ms=(_num(form, "opt_pack_gap_ms", 0, strict=strict)
                         if form.get("opt_pack_gap_ms") else 0),
            pack_delimiter=form.get("opt_pack_delimiter", ""),
            pack_max_bytes=(_num(form, "opt_pack_max_bytes", 0, strict=strict)
                            if form.get("opt_pack_max_bytes") else 0))
    if "opt_content_rules_shown" in form:
        options["content_rules"] = _content_rules_from_form(form, strict)
    if "opt_line_actions_shown" in form:
        options["line_actions"] = _line_actions_from_form(form)
    if "opt_modbus_unit_map" in form:
        options["modbus_unit_map"] = _parse_unit_map(form.get("opt_modbus_unit_map", ""), strict)
    if "opt_modbus_holdoff_s" in form:
        options["modbus_holdoff_s"] = (_num(form, "opt_modbus_holdoff_s", 0, strict=strict)
                                       if form.get("opt_modbus_holdoff_s", "").strip() else 0)
    if "opt_modbus_cache_ms" in form:
        options["modbus_cache_ms"] = (_num(form, "opt_modbus_cache_ms", 0, strict=strict)
                                      if form.get("opt_modbus_cache_ms", "").strip() else 0)
    if "opt_modbus_urgent" in form:
        options["modbus_urgent"] = form.get("opt_modbus_urgent", "").strip()
    if "opt_modbus_client_framing" in form:
        options["modbus_client_framing"] = form.get("opt_modbus_client_framing", "tcp").strip()
    if "opt_modbus_response_timeout_s" in form:  # blank: the default
        options["modbus_response_timeout_s"] = (
            _num(form, "opt_modbus_response_timeout_s", MODBUS_TIMEOUT_DEFAULT_S,
                 strict=strict, cast=float)
            if form.get("opt_modbus_response_timeout_s", "").strip() else MODBUS_TIMEOUT_DEFAULT_S)
    return {
        "id": form.get("id") or None,
        "name": (form.get("name", "").strip() if strict else form.get("name", "")),
        "enabled": _checkbox(form, "enabled"),
        "kind": form.get("kind", "net"),
        "serial": _serial_dict(form, "serial_", strict),
        "serial_b": _serial_dict(form, "serial_b_", strict),
        "network": network,
        "options": options,
        "mqtt": {
            "enabled": _checkbox(form, "mqtt_enabled"),
            "host": form.get("mqtt_host", "").strip(),
            "port": _num(form, "mqtt_port", 1883, strict=strict),
            "base_topic": form.get("mqtt_base_topic", "").strip(),
            "qos": _num(form, "mqtt_qos", 0, strict=strict),
            "tls": _checkbox(form, "mqtt_tls"),
            "username": form.get("mqtt_username", "").strip(),
            "password": form.get("mqtt_password", ""),
            **({"client_id": form.get("mqtt_client_id", "").strip()}
               if "mqtt_client_id" in form else {}),
            **({"payload_format": form.get("mqtt_payload_format", "plain"),
                "sparkplug_group_id": form.get("mqtt_sparkplug_group_id", "").strip() or "ser2net",
                "sparkplug_node_id": form.get("mqtt_sparkplug_node_id", "").strip()}
               if "mqtt_payload_format" in form else {}),
            **({"sparkplug_primary_host_id": form.get("mqtt_sparkplug_primary_host_id", "").strip()}
               if "mqtt_sparkplug_primary_host_id" in form else {}),
            **({"apply_retained_set": _checkbox(form, "mqtt_apply_retained_set")}
               if "mqtt_apply_retained_set_shown" in form else {}),
            **({"line_end": form.get("mqtt_line_end", "lf")} if "mqtt_line_end" in form else {}),
            **({"tx_enabled": _checkbox(form, "mqtt_tx_enabled")}
               if "mqtt_tx_shown" in form else {}),
            **({"unit_status": _checkbox(form, "mqtt_unit_status")}
               if "mqtt_unit_status_shown" in form else {}),
            **({"retain": _checkbox(form, "mqtt_retain")}
               if "mqtt_retain_shown" in form else {}),
            **({"value_format": form.get("mqtt_value_format", "text")}
               if "mqtt_value_format" in form else {}),
            **({"ha_discovery": _checkbox(form, "mqtt_ha_discovery"),
                "ha_prefix": form.get("mqtt_ha_prefix", "").strip() or "homeassistant"}
               if "mqtt_ha_shown" in form else {}),
            **({"protocol": form.get("mqtt_protocol", "3.1.1")}
               if "mqtt_protocol" in form else {}),
            **({"clean_start": _checkbox(form, "mqtt_clean_start"),
                "session_expiry_s": _num(form, "mqtt_session_expiry_s", 0, strict=strict),
                "message_expiry_s": _num(form, "mqtt_message_expiry_s", 0, strict=strict)}
               if "mqtt_v5_shown" in form else {}),
            **({"ca_file": form.get("mqtt_ca_file", "").strip(),
                "client_cert": form.get("mqtt_client_cert", "").strip(),
                "client_key": form.get("mqtt_client_key", "").strip(),
                # never shown in the form: blank keeps the stored one
                # (_preserve_unmanaged_fields)
                "client_key_password": form.get("mqtt_client_key_password", ""),
                "tls_check_hostname": _checkbox(form, "mqtt_tls_check_hostname")}
               if "mqtt_ca_file" in form else {}),
        },
        "modbus_poll": {
            "interval_s": _num(form, "modbus_poll_interval_s", 5.0, strict=False, cast=float),
            "points": _parse_modbus_points(form.get("modbus_points", ""), strict),
            **({"block_reads": _checkbox(form, "modbus_block_reads"),
                "block_gap": (_num(form, "modbus_block_gap", 0, strict=strict)
                              if form.get("modbus_block_gap", "").strip() else 0)}
               if "modbus_block_reads_shown" in form else {}),
        },
    }


def _line_actions_from_form(form: Form) -> list:
    """The line actions of a mapping form: the rows it shows (opt_line_actions_shown says how
    many; row N's fields are opt_laN_name, _steps and _confirm). An empty row is left out."""
    try:
        rows = int(form.get("opt_line_actions_shown") or 0)
    except ValueError:
        rows = 0
    out = []
    for i in range(max(0, min(rows, linesteps.ACTIONS_MAX + 1))):   # (as the content rules)
        key = f"opt_la{i}_"
        name, steps = form.get(key + "name", "").strip(), form.get(key + "steps", "").strip()
        if name or steps:
            out.append({"name": name, "steps": steps,
                        "confirm": _checkbox(form, key + "confirm")})
    return out


def _content_rules_from_form(form: Form, strict: bool) -> list:
    """The content rules of a mapping form: the rows it shows (opt_content_rules_shown says
    how many; row N's fields are opt_crN_name, _match, _pattern, _direction, _interval_s,
    _enabled and _reason, why ser2netweb switched it off: kept while it is off). A row with
    neither a name nor a pattern is left out. `strict` (a save): a time between
    notifications that is no number is refused; else it reads as the default."""
    try:
        rows = int(form.get("opt_content_rules_shown") or 0)
    except ValueError:
        rows = 0
    out = []
    # (one row more than a mapping may have: the save then says there are too many)
    for i in range(max(0, min(rows, CONTENT_RULES_MAX + 1))):
        key = f"opt_cr{i}_"
        name, pattern = form.get(key + "name", "").strip(), form.get(key + "pattern", "")
        if not name and not pattern:
            continue
        enabled = _checkbox(form, key + "enabled")
        out.append({"name": name, "match": form.get(key + "match", "text"), "pattern": pattern,
                    "direction": form.get(key + "direction", "from_device"),
                    "min_interval_s": _num(form, key + "interval_s", CONTENT_INTERVAL_DEFAULT_S,
                                           strict=strict),
                    "enabled": enabled,
                    "disabled_reason": "" if enabled else form.get(key + "reason", "")})
    return out


def _modbus_points_json(mapping: MappingConfig) -> str:
    pts = [{"name": p.name, "unit": p.unit, "fn": p.fn, "address": p.address,
            "dtype": p.dtype, "scale": p.scale, **({"writable": True} if p.writable else {}),
            # the options only when set (their defaults keep a point as before)
            **{k: getattr(p, k) for k in ("min", "max", "allowed") if getattr(p, k) is not None},
            **({"poll": p.poll} if p.poll is not True else {}),
            **({"word_order": p.word_order} if p.word_order != "ABCD" else {}),
            **{k: getattr(p, k) for k in ("bit", "length", "pulse_ms", "safe_value",
                                          "safe_after_s") if getattr(p, k) is not None},
            **{k: getattr(p, k) for k in POINT_HA_KEYS if getattr(p, k)}}
           for p in mapping.modbus_poll.points]
    return json_text(pts, indent=2) if pts else ""


def json_text(value: object, **kwargs: Any) -> str:
    """JSON with non-ASCII text as it is ("Sıcaklık", not S\\u0131cakl\\u0131k), so it can be
    read and edited; escaped only if it holds what UTF-8 can't carry (an unpaired surrogate,
    which an edit refuses: see config.unstorable_text)."""
    text = json.dumps(value, ensure_ascii=False, **kwargs)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, **kwargs)
    return text


def _keep_point_options(new_map: MappingConfig, existing: MappingConfig,
                        options: Mapping[str, Callable[[ModbusPoint], bool]] | None = None,
                        ) -> None:
    """A form that can't carry the points' options (an older peer's): each point keeps the
    stored ones of the point with its name. ``options``: which (_POINT_OPTIONS)."""
    stored = {p.name: p for p in existing.modbus_poll.points}
    for p in new_map.modbus_poll.points:
        if (old := stored.get(p.name)) is not None:
            for key, fits in (_POINT_OPTIONS if options is None else options).items():
                if fits(p):
                    setattr(p, key, getattr(old, key))


def _parse_unit_map(raw: str, strict: bool) -> dict:
    """A Modbus gateway's unit map as the form takes it: pairs such as "255=1, 0=1" (the unit
    id a master sends = the RTU unit the request goes to), separated by commas or spaces.
    ``strict``: a pair that is not one, or an id sent to two units, raises ValueError; else
    it is left out (of an id's pairs the first counts)."""
    out: dict = {}
    for item in re.split(r"[\s,;]+", raw or ""):
        if not item:
            continue
        sent, eq, unit = item.partition("=")
        if eq and re.fullmatch(r"[0-9]{1,5}", sent) and re.fullmatch(r"[0-9]{1,5}", unit):
            before = out.setdefault(str(int(sent)), int(unit))
            if strict and before != int(unit):
                raise ValueError(_("The unit map sends unit id {0} to RTU unit {1} and to {2}: "
                                   "name each id once.").format(int(sent), before, int(unit)))
        elif strict:
            raise ValueError(_("The unit map is a list of pairs such as 255=1 (the unit id a "
                               "master sends = the RTU unit it goes to); {0} is not one.").format(
                                   repr(item[:40])))
    return out


_POINT_KEYS = tuple(f.name for f in dataclasses.fields(ModbusPoint))


def _parse_modbus_points(raw: str, strict: bool) -> list:
    """The points JSON of a mapping form: a list of point objects (one object alone is a list
    of one; blank: no points). ``strict`` (a save): anything else raises ValueError saying
    what is wrong — where the JSON breaks (line and column), which point is not an object,
    a key that looks like a misspelt one ("adress"; other unknown keys are left alone, as
    everywhere else: a newer node's). Not strict (showing a refused form again): what can't
    be read is left out."""
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        points = json.loads(raw)
    except json.JSONDecodeError as e:
        if strict:
            raise ValueError(_("Modbus poll points: the JSON is not valid at line {0}, column "
                               "{1}: {2}.").format(e.lineno, e.colno, e.msg)) from None
        return []
    except (ValueError, RecursionError):  # (nested too deeply)
        if strict:
            raise ValueError(_("Modbus poll points must be a valid JSON array of objects.")) from None
        return []
    if isinstance(points, dict):
        points = [points]
    if not isinstance(points, list):
        if strict:
            raise ValueError(_("Modbus poll points must be a valid JSON array of objects."))
        return []
    if not strict:
        return [p for p in points if isinstance(p, dict)]
    for i, p in enumerate(points, 1):
        if not isinstance(p, dict):
            raise ValueError(_("Modbus poll point #{0} is not an object.").format(i))
        if unstorable_text(p) is not None:
            raise ValueError(_("Modbus poll point #{0} has a character that can't be stored: "
                               "an unpaired surrogate escape (\\ud800 to \\udfff).").format(i))
        for key in p:
            if key in _POINT_KEYS:
                continue
            near = difflib.get_close_matches(str(key), _POINT_KEYS, n=1, cutoff=0.7)
            if near:
                raise ValueError(_("Modbus poll point #{0} ({1}): unknown key {2}. Did you "
                                   "mean {3}?").format(i, repr(p.get("name"))[:40],
                                                      json.dumps(key), json.dumps(near[0])))
    return points


def _mapping_from_form(form: Form) -> dict:
    return _build_mapping_dict(form, strict=True)


def in_text_box(value: str) -> str:
    """`value` as a browser sends it back from <input type=text value=...>: a NUL read as
    U+FFFD, CR and LF taken out."""
    return value.replace("\0", "\ufffd").replace("\r", "").replace("\n", "")


_ESCAPES = {"\r": "\\r", "\n": "\\n", "\t": "\\t"}


def escaped_text(value: str) -> str:
    r"""A text of escapes (config.poll_bytes: \r \n \t \\ \xHH; the packing delimiter) as
    its box shows it: a control character stored as it is (by the REST API, an import or
    by hand) written as its escape, which reads back as the same bytes; the rest as it
    is."""
    return "".join(_ESCAPES.get(ch) or (f"\\x{ord(ch):02x}" if ord(ch) < 0x20 or ord(ch) == 0x7F
                                         else ch) for ch in value)


# what the box of a _TEXT_INPUTS field shows (and a browser posts back unchanged)
_TEXT_SHOWN = {"opt_pack_delimiter": escaped_text, "opt_poll_string": escaped_text}


def text_shown(field: str, value: str) -> str:
    """What saving the form unchanged posts for a _TEXT_INPUTS `field` holding `value`."""
    return _TEXT_SHOWN.get(field, in_text_box)(value)


# "1" once app.js saw a side's "Find this device by its USB identity" box changed: ticked
# anew, it binds to the adapter that has the port name now (apply_usb_match)
USB_ANEW = "usb_match_anew"


def _stays_bound(old: SerialSettings, port: dict[str, Any] | None, ports: Ports) -> bool:
    """Whether a side bound to a USB identity (`old`) keeps it as it is when its port name and
    its box are unchanged; `port`: the listed port with that name now (None: there is none).
    It does unless `port` is the bound adapter: the identity is then read from it again (it
    may say more now: a serial number). An adapter in another USB socket than the binding
    names (location) counts as the bound one when no other port is, and only with a serial
    number of its own, the binding's: an identical adapter without one could be another."""
    want = old.identity
    if port is None or not port.get("vid") or not port.get("pid"):
        return True
    if serial_io._match_listed(port, want):
        return False
    adapter = {k: v for k, v in want.items() if k != "location"}
    return not (want.get("location") and adapter.get("vid") and adapter.get("pid")
                and adapter.get("serial_number") and serial_io._match_listed(port, adapter)
                and not any(serial_io._match_listed(p, want) for p in ports))


def apply_usb_match(mapping: MappingConfig, form: Form, ports: Ports,
                    existing: MappingConfig | None = None, strict: bool = True) -> None:
    """Set each serial side's stable USB identity (serial.match) from the form's
    "find this device by its USB identity" box: the selected port's VID/PID (+ serial
    number when it has one), so the engine re-finds the adapter after COMx / ttyUSBx
    renumbering. A side that is bound already, its port name unchanged and its box not
    ticked anew (USB_ANEW), stays bound to its adapter, whichever has that name now (two
    swapped names at a reboot; the bound one is unplugged): _stays_bound.
    Raises ValueError when the box is set for a port without a USB identity (not strict:
    that side keeps its stored identity instead)."""
    for prefix, settings, old in (("serial_", mapping.serial, existing.serial if existing else None),
                                  ("serial_b_", mapping.serial_b, existing.serial_b if existing else None)):
        if f"{prefix}usb_match_shown" not in form or (prefix == "serial_b_" and mapping.kind != "serialbridge"):
            continue
        if not _checkbox(form, prefix + "usb_match"):
            settings.match = {}
            continue
        port = portlist.find(ports, settings.port, resolve=True)  # (this node's ports)
        if (old is not None and old.identity and not _checkbox(form, prefix + USB_ANEW)
                and canonical_device(settings.port) == canonical_device(old.port)
                and _stays_bound(old, port, ports)):
            settings.match = dict(old.match)
        elif port is not None and port.get("vid") and port.get("pid"):
            # a binding to a USB socket too (location, set through the REST API or by hand)
            # stays one, to the socket the adapter is in now
            keys = ("vid", "pid", "serial_number") + (
                ("location",) if old is not None and old.identity.get("location") else ())
            settings.match = {k: port[k] for k in keys if port.get(k)}
        elif port is None and old is not None and old.match:
            settings.match = dict(old.match)  # not plugged in now: keep what it was bound to
        elif strict:
            raise ValueError(_("{0} has no USB identity (VID/PID) to find it by; untick “Find "
                               "this device by its USB identity”.").format(settings.port or _("This port")))
        else:
            settings.match = dict(old.match) if old is not None else {}


def mapping_from_form(form: Form, existing: MappingConfig | None, ports: Ports) -> MappingConfig:
    """The mapping a submitted mapping form describes: parsed (a value it can't read
    raises ValueError / TypeError ...), with the stored values of `existing` (None: a new
    mapping) kept for what the form doesn't post (_preserve_unmanaged_fields), but for what
    can't apply to the mode or protocol chosen (_reset_unfitting), and the USB
    identity set from the form (apply_usb_match, with this node's `ports`). The save of
    the local UI and of a cluster remote edit."""
    mapping = MappingConfig.from_dict(_mapping_from_form(form))
    _preserve_unmanaged_fields(mapping, existing, form)
    _reset_unfitting(mapping, existing, form)
    apply_usb_match(mapping, form, ports, existing)
    return mapping


def _reset_unfitting(m: MappingConfig, existing: MappingConfig | None, form: Form) -> None:
    """After another type, mode or protocol was chosen: a setting of a block the form hides
    now that the mapping can't have any more (MappingConfig.validate would refuse it, for a
    field that can't be seen) goes back to its default, with a note in m.input_notes that the
    save's notice shows. A Modbus gateway's poll points go too: their box is not posted, or
    stays in view for a serial-to-serial bridge. (In a form that is refused nothing is
    reset: mapping_for_rerender.)"""
    def reset(section: str, attr: str, value: Any, why: str, said: str) -> None:
        part = _section(m, section)
        m.input_notes.append(FieldNote(f"{section}.{attr}", "replaced", getattr(part, attr),
                                       value, why=why, warning=said))
        setattr(part, attr, value)

    net, mq = m.network, m.mqtt
    gateway = m.kind == "net" and net.protocol == "modbus"
    if m.kind == "net" and net.mode == "udp" and net.tls and "network_tls_cert" not in form:
        reset("network", "tls", False, "TLS does not apply to UDP",
              _("TLS is off now: it doesn’t apply to UDP."))
    if (m.kind == "net" and net.protocol == "rfc2217" and net.max_connections > 1
            and "network_max_connections" not in form):
        reset("network", "max_connections", 1, "RFC 2217 takes a single connection",
              _("Max connections is 1 now: RFC 2217 takes a single connection."))
    if (not gateway and mq.enabled and mq.payload_format == "sparkplug_b"
            # (a serial bridge's hidden MQTT section is posted all the same)
            and (m.kind == "serialbridge" or "mqtt_payload_format" not in form)):
        reset("mqtt", "payload_format", "plain", "only a Modbus gateway publishes Sparkplug B",
              _("The MQTT payload format is plain now: only a Modbus gateway publishes "
                "Sparkplug B."))
    if m.kind == "serialbridge" or (not gateway and "modbus_points" not in form):
        points = m.modbus_poll.points or (existing.modbus_poll.points if existing else [])
        if points:
            reset("modbus_poll", "points", [], f"{len(points)} poll points removed: only a "
                  "Modbus gateway has them",
                  ngettext("{0} Modbus poll point was removed: only a Modbus gateway has them.",
                           "{0} Modbus poll points were removed: only a Modbus gateway has them.",
                           len(points)).format(len(points)))


def mapping_for_rerender(form: Form, existing: MappingConfig | None,
                         ports: Ports) -> MappingConfig:
    """The mapping to show again in a form that came back with an error (local or a
    cluster peer's): what was submitted, read leniently, with what a save would keep —
    the stored values for fields the form didn't post, the USB identity — so saving the
    form shown again never silently resets them, and the posted id, so the next save still
    edits that mapping. Points that can't be read are left out: the form shows their text
    as it was posted (_reshown_points). Never raises."""
    posted_id = form.get("id") or ""
    try:
        d = _build_mapping_dict(form, strict=False)
        try:
            mapping = MappingConfig.from_dict(d)
        except Exception:  # (a point that is not one): the rest of the form still counts
            d["modbus_poll"]["points"] = []
            mapping = MappingConfig.from_dict(d)
    except Exception:
        mapping = MappingConfig(name=str(form.get("name", "")))
    if valid_mapping_id(posted_id):
        mapping.id = posted_id
    try:
        _preserve_unmanaged_fields(mapping, existing, form)
        if existing is not None and "modbus_points" not in form:
            # another protocol chosen: its points stay in their box, for the way back
            mapping.modbus_poll.points = copy.deepcopy(existing.modbus_poll.points)
        apply_usb_match(mapping, form, ports, existing, strict=False)
    except Exception:  # (stored values that don't fit the posted ones: shown as posted)
        pass
    return mapping


# Blocks of the form a node reads only from this version on: the fleet view leaves them
# out of the form for a peer running an older version, which would not keep them. A new
# field of the form goes into one (tests/cluster/test_mixed_version_edit.py names a field an older
# peer would be shown); the MQTT client ID is in none: every version's save reads it.
#   block (as _mapping_form.html names it) -> the first version that reads it
FORM_BLOCKS_SINCE = {
    "usb_match": (2, 8, 0),         # "Find this device by its USB identity"
    "trace_rotation": (2, 8, 0),    # trace file size / rotated files kept
    "payload_format": (2, 8, 0),    # MQTT payload format (Sparkplug B)
    "retained_set": (2, 8, 1),      # re-apply a retained /set
    "rfc2217_restore": (2, 8, 1),   # restore the serial settings after an RFC 2217 client
    "udp_reply": (2, 8, 1),         # UDP reply address and peer timeout
    # serial ports and the network side
    "port_lock": (2, 9, 0),         # TIOCEXCL, UUCP lock files
    "dual_stack": (2, 9, 0),        # "All interfaces (IPv4 + IPv6)", :: is IPv6 only
    "udp_targets": (2, 9, 0),       # UDP targets for the device's output, broadcast
    "tls_checks": (2, 9, 0),        # TLS CA file, fingerprints, client CA
    "tls_key_password": (2, 9, 0),  # TLS key password
    "disconnect_without_device": (2, 9, 0),
    "rfc2217_signature": (2, 9, 0),
    "poll_string": (2, 9, 0),       # poll string, interval, also with clients
    "no_data_alarm": (2, 9, 0),
    "console_encoding": (2, 9, 0),
    "serial_mqtt": (2, 9, 0),       # MQTT line end, writes on <topic>/tx
    # MQTT and Modbus
    "mqtt_retain": (2, 9, 0),
    "mqtt_tls_files": (2, 9, 0),    # CA file, client certificate and key, host name check
    "primary_host": (2, 9, 0),      # Sparkplug primary host ID
    "modbus_gateway": (2, 9, 0),    # gateway response timeout, unit map
    "block_reads": (2, 9, 0),
    "point_options": (2, 9, 0),     # point keys of 2.9 (min, max, word_order ...), editor
    "value_format": (2, 9, 0),      # MQTT values as JSON
    "unit_status": (2, 9, 0),       # <topic>/unit<N>/status
    "mqtt5": (3, 1, 0),             # MQTT version, clean start, session and message expiry
    "point_safety": (3, 1, 0),      # point keys of 3.1: pulse_ms, safe_value, safe_after_s
    # sharing a port
    "packing": (3, 1, 0),           # packing gap, delimiter, frame size
    "writer_ips": (3, 1, 0),        # writer client IPs
    "open_on_connect": (3, 1, 0),   # the port only while a client is connected, linger
    "pool": (3, 1, 0),              # port pool
    "failover": (3, 1, 0),          # other connect-out targets, back to the first
    "content_rules": (3, 6, 0),     # content rules: notifications on traffic content
    "ha_discovery": (3, 13, 0),     # Home Assistant's discovery, its keys of the points
    "usb_rebind": (3, 12, 1),       # an edit keeps the bound USB adapter; its box ticked anew
    "modbus_line": (3, 13, 0),      # a gateway's pause for silent units, urgent requests, RTU, memory
    "local_echo": (3, 13, 0),       # an RS-485 adapter that echoes what is sent
    "line_actions": (3, 13, 0),     # named DTR / RTS patterns
    "break_ms": (3, 13, 0),         # how long a serial BREAK lasts
    "console_replay": (3, 13, 0),   # the device's last output when a console opens
}


def blocks_not_read(version: tuple[int, int, int] | None) -> frozenset[str]:
    """The FORM_BLOCKS_SINCE blocks a node running *version* (a (major, minor, patch);
    None: unknown) doesn't read."""
    if version is None:
        return frozenset(FORM_BLOCKS_SINCE)
    return frozenset(b for b, since in FORM_BLOCKS_SINCE.items() if version < since)


class FormValues(html.parser.HTMLParser):
    """The value of each named field of a rendered form, as the browser starts with it:
    a checkbox "1" ticked / "" not, a select its selected option (else its first), a
    textarea its text (its first line break dropped). Hidden, file and password inputs are
    left out. The first field of a name counts. (A mapping's form; a CAN bus's too, whose
    fields' names are their data-k: can_pages.can_form_defaults.)"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, str] = {}
        self._select: str | None = None
        self._first: str | None = None
        self._area: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        name = a.get("name", "")
        if tag == "input" and name and a.get("type") not in ("hidden", "file", "password"):
            checkable = a.get("type") in ("checkbox", "radio")
            self.values.setdefault(name, ("1" if "checked" in a else "") if checkable
                                   else a.get("value", ""))
        elif tag == "select" and name:
            self._select, self._first = name, None
        elif tag == "option" and self._select:
            if self._first is None:
                self._first = a.get("value", "")
            if "selected" in a:
                self.values.setdefault(self._select, a.get("value", ""))
        elif tag == "textarea" and name and name not in self.values:
            self._area = name
            self.values[name] = ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "select" and self._select:
            self.values.setdefault(self._select, self._first or "")
            self._select = None
        elif tag == "textarea" and self._area:
            text = self.values[self._area]
            self.values[self._area] = text[1:] if text.startswith("\n") else text
            self._area = None

    def handle_data(self, data: str) -> None:
        if self._area:
            self.values[self._area] += data


_FORM_DEFAULTS: dict[str, str] | None = None


@pass_environment
def form_defaults(env: Environment | None = None) -> dict[str, str]:
    """(3.10.0) Each field of a new mapping's form and its value (FormValues): what
    static/app.js counts the changed settings of the form's folded sections against.
    Rendered and read once per process: the values don't depend on the language, and the
    device and bind address offered are in no folded section. The template calls it (a
    context value, form_context), so that this work is done where the form is rendered, off
    the event loop, with the server's templates (`env`), compiled already; None: a fresh
    environment (the tests)."""
    global _FORM_DEFAULTS
    if _FORM_DEFAULTS is None:
        from types import SimpleNamespace

        if env is None:
            from ..server import make_templates
            env = make_templates().env
        page = env.get_template("_mapping_form.html").render(
            request=SimpleNamespace(state=SimpleNamespace(csrf_token="", user=None)),
            **form_context(MappingConfig(name=""), [], [], is_new=True, live_settings=True,
                           with_defaults=False))
        parser = FormValues()
        parser.feed(page)
        parser.close()
        _FORM_DEFAULTS = parser.values
    return _FORM_DEFAULTS


def _usb_moved(side: SerialSettings, ports: Ports,
               links: dict[str, str] | None = None) -> dict[str, str] | None:
    """For a serial side bound to a USB identity, when its port name belongs to another USB
    adapter now (which the engine doesn't open, serial_io.resolve): that one's identity
    ("here") and the port the bound adapter is now ("device", "" when it isn't there); with
    "socket" when it is the bound adapter itself, in another USB socket."""
    want, here = side.identity, portlist.choice(ports, side.port, links)["port"]
    if not want or here is None or not here.get("vid") or serial_io._match_listed(here, want):
        return None
    if not _stays_bound(side, here, ports):
        # (the bound adapter in another USB socket: a save binds it there, apply_usb_match)
        return {"here": identity_text(here), "device": "", "socket": "1"}
    return {"here": identity_text(here),
            "device": next((str(p.get("device")) for p in ports
                            if serial_io._match_listed(p, want)), "")}


def form_context(mapping: MappingConfig, ports: Ports, ips: list, *, is_new: bool,
                 error: str | None = None, remote: dict | None = None,
                 hide: frozenset[str] = frozenset(), rev: str = "",
                 links: dict[str, str] | None = None, mqtt_stored: str = "",
                 tls_stored: str | None = None, form: Form | None = None,
                 mqtt_key_stored: str | None = None, live: dict | None = None,
                 live_settings: bool = False, with_defaults: bool = True) -> dict:
    """What _mapping_form.html is rendered with (every place that shows the form);
    `hide`: blocks the node that saves it doesn't read (blocks_not_read); `rev`: the
    stored mapping's revision (config.mapping_revision) on the node that saves it;
    `links`: the other names of the serial ports (portlist.links). The stored MQTT
    password, TLS key password and MQTT client key password are never shown, only whether
    there is one (`mqtt_stored`, `tls_stored`, `mqtt_key_stored`; None: the form goes by the
    mapping it shows), and after an error what was typed and the remove boxes of the
    submitted `form` (mqtt_password_view, tls_password_view, mqtt_key_password_view) and
    its points JSON as it was posted (_reshown_points) and the USB boxes ticked anew
    ("usb_anew"). "usb_moved": _usb_moved of each serial side. `live`: the mapping's live change
    and its differences from the default (ops.live_box; None: none); `live_settings`:
    the node that saves it has live and default settings (this one; a peer with the cap
    live-settings): the form offers "Apply and save as default". `with_defaults`: with a
    new mapping's field values (form_defaults), for the sections' "N changed"."""
    out = {"mapping": mapping, "is_new": is_new, "live": live,
           "usb_anew": [p for p in ("serial_", "serial_b_")
                        if form is not None and _checkbox(form, p + USB_ANEW)],
           "usb_moved": {p: moved for p, side in (("serial_", mapping.serial),
                                                  ("serial_b_", mapping.serial_b))
                         if (moved := _usb_moved(side, ports, links))},
           "live_settings": live_settings, "content_rules_max": CONTENT_RULES_MAX,
           "line_presets": linesteps.PRESETS, "line_actions_max": linesteps.ACTIONS_MAX,
           "modbus_points_json": (_reshown_points(form, mapping) if form is not None
                                  else _modbus_points_json(mapping)),
           "ports": portlist.visible(ports), "ips": ips, "error": error, "remote": remote,
           "hide": hide, "rev": rev, "links": links or {},
           # what a new mapping's form holds: its folded sections' "N changed" (3.10.0)
           "form_defaults": form_defaults if with_defaults else None,
           **mqtt_password_view(mqtt_stored, form)}
    if tls_stored is not None:
        out.update(tls_password_view(tls_stored, form))
    if mqtt_key_stored is not None:
        out.update(mqtt_key_password_view(mqtt_key_stored, form))
    return out


def _preserve_unmanaged_fields(new_map: MappingConfig, existing: MappingConfig | None,
                               form: Form | None = None) -> None:
    """Carry over what an edit's form did not set, so editing an existing mapping never
    silently discards it: the settings the form doesn't have (_UNMANAGED_FIELDS), the
    not-always-posted fields the submitted `form` lacks (_OPTIONAL_FORM_FIELDS; no form
    = none posted), a one-line text field posted back unchanged although it can't show
    the stored value (_TEXT_INPUTS: a banner, close-on string or packing delimiter with a
    NUL, CR or LF,
    in_text_box), the stored MQTT password and TLS key password, which the form never
    shows, when it keeps them (mqtt_password_from_form; a blank key password field), the
    dual-stack choice of a form that doesn't offer it, the per-point Modbus fields a
    form from before 2.8.0 leaves out and the points' options (min, max, ...; pulse_ms,
    safe_value, safe_after_s) of a form whose points JSON can't carry them
    (_keep_point_options). No-op when creating."""
    if existing is None:
        return
    posted = form is not None
    form = {} if form is None else form
    keep = [(section, attrs) for section, attrs in _UNMANAGED_FIELDS.items()]
    keep += [(section, attrs) for marker, (section, attrs) in _OPTIONAL_FORM_FIELDS.items()
             if marker not in form]
    for section, attrs in keep:
        cur, old = _section(new_map, section), _section(existing, section)
        for attr in attrs:
            setattr(cur, attr, copy.deepcopy(getattr(old, attr)))
    for field, (section, attr) in _TEXT_INPUTS.items():
        cur, old = _section(new_map, section), _section(existing, section)
        if field in form and getattr(cur, attr) == text_shown(field, getattr(old, attr)):
            setattr(cur, attr, getattr(old, attr))
    if "modbus_point_options_shown" not in form and "modbus_points" in form:
        _keep_point_options(new_map, existing)
    if posted:
        new_map.mqtt.password = mqtt_password_from_form(form, existing.mqtt.password)
        if "mqtt_host" not in form and not form.get("mqtt_password"):
            # a serial-to-serial bridge's form has no MQTT section: it keeps all of it
            new_map.mqtt.password = existing.mqtt.password
        if "mqtt_ca_file" in form and form.get("mqtt_client_key_password", "") in ("", REDACTED):
            # nor the MQTT client key password: a blank field keeps it, unless the remove
            # box is ticked (a form without the MQTT TLS block keeps all of it, above)
            new_map.mqtt.client_key_password = (
                "" if _checkbox(form, "mqtt_client_key_password_clear")
                else existing.mqtt.client_key_password)
        net = new_map.network
        if not form.get("network_tls_key_password", ""):
            # the form never shows the stored TLS key password: a blank field (or a form
            # without it: an older node's) keeps it, unless the remove box is ticked
            net.tls_key_password = ("" if _checkbox(form, "network_tls_key_password_clear")
                                    else existing.network.tls_key_password)
        if "network_dual_stack_shown" not in form:
            # an older node's form (which may list this node's choices all the same): the
            # stored setting stays while the bind IP is a wildcard
            if form.get("network_bind_ip") == netinfo.BOTH_FAMILIES:
                net.dual_stack = True
            elif not net.both_families:
                net.dual_stack = False
    # every 2.8.0+ form has the A side's USB-identity marker (its block is never hidden)
    if "serial_usb_match_shown" not in form:
        _keep_point_fields(new_map, existing)
    # (after "writable" is back: the keys of 3.1 are kept for a writable point only)
    if "modbus_point_safety_shown" not in form and "modbus_points" in form:
        _keep_point_options(new_map, existing, _POINT_OPTIONS_3_1)  # a form from before 3.1
    if "modbus_point_ha_shown" not in form and "modbus_points" in form:
        _keep_point_options(new_map, existing, _POINT_OPTIONS_3_13)


def _keep_point_fields(new_map: MappingConfig, existing: MappingConfig) -> None:
    """A form from before 2.8.0 (an older cluster node's) lists the Modbus points without
    "writable" (_POINT_FIELDS_SINCE_2_8): each point keeps the stored value of the point
    with the same name — "writable" only while it is still a coil or holding register."""
    stored = {p.name: p for p in existing.modbus_poll.points}
    for p in new_map.modbus_poll.points:
        old = stored.get(p.name)
        if old is None:
            continue
        for attr in _POINT_FIELDS_SINCE_2_8:
            setattr(p, attr, getattr(old, attr))
        if p.fn not in (1, 3):
            p.writable = False


def tls_password_view(stored: str, form: Form | None = None) -> dict:
    """What _mapping_form.html shows of a mapping's TLS key password: whether one is stored,
    never the password itself; re-drawn after an error, what was typed and the remove box
    (without these, the form goes by the mapping it shows)."""
    return {"tls_pw_stored": bool(stored),
            "tls_pw_typed": form.get("network_tls_key_password", "") if form is not None else "",
            "tls_pw_clear": form is not None and _checkbox(form, "network_tls_key_password_clear")}


def mqtt_key_password_view(stored: str, form: Form | None = None) -> dict:
    """The same for the MQTT client key password (mqtt.client_key_password)."""
    return {"mqtt_key_pw_stored": bool(stored),
            "mqtt_key_pw_typed": form.get("mqtt_client_key_password", "") if form is not None else "",
            "mqtt_key_pw_clear": form is not None and _checkbox(form, "mqtt_client_key_password_clear")}


def _reshown_points(form: Form, mapping: MappingConfig) -> str:
    """The points JSON of a refused form, to show it again: the text as it was posted (a
    typo in it is then fixed, not lost, and Save never stores the points it could not read
    as none), or the mapping's points when the form did not post them."""
    if "modbus_points" in form:
        return str(form.get("modbus_points") or "")
    return _modbus_points_json(mapping)


_Rendered = TypeVar("_Rendered")   # a page, or the coroutine that renders it


def _form_error(render: Callable[..., _Rendered], request: Request, state: AppState,
                form: Form, message: str) -> _Rendered:
    """Re-render the mapping form with the submitted values and an error banner (by
    `render`, whose answer it returns: Ctx.arender's is to be awaited). It
    carries the mapping's current revision: the save checks the revision before anything
    else, so the error is either that it changed (a second save then replaces the
    changes, as the banner says) or about the values. A mapping deleted meanwhile is
    shown as a new one: saving it adds it again."""
    ports = state.ports.get()
    stored = state.config.get_mapping(form.get("id") or "")
    mapping = mapping_for_rerender(form, stored, ports)
    rev = mapping_revision(state.config.secret_key, stored) if stored is not None else ""
    from .ops import mapping_live_box   # (ops imports this module)
    from .bootenv import form_view
    from .common import current_user, has_role
    # (the Bootloader part, an admin's: static/bootenv.js shows what was typed in it again)
    me = current_user(request) if request is not None else None
    bootloader = (form_view(state, stored.id if stored is not None else "")
                  if has_role(me, "admin") else None)
    return render(request, "_mapping_form.html", status_code=400, bootloader=bootloader,
                  **form_context(mapping, ports, netinfo.list_ip_candidates(),
                                 is_new=stored is None, error=message, rev=rev,
                                 links=portlist.links(portlist.visible(ports),
                                                      (mapping.serial.port, mapping.serial_b.port)),
                                 mqtt_stored=stored.mqtt.password if stored else "",
                                 tls_stored=stored.network.tls_key_password if stored else "",
                                 mqtt_key_stored=stored.mqtt.client_key_password if stored else "",
                                 form=form, live_settings=True,
                                 live=mapping_live_box(state, stored.id) if stored else None))
