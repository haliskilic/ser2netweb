"""Edits through the mapping form that change (or refuse) more than they say.

The form as a browser posts it (tests/_formsubmit.py), saved through the routes of the web
app in this process (tests/_asgi.App; no port is opened: every mapping is disabled):

  * a mapping bound to a USB identity whose port name another adapter has now (two adapters
    swapped names at a reboot; the bound one is unplugged): an unrelated edit keeps it bound
    to its own adapter, and the form says which adapter has the name; the box ticked anew
    (static/app.js: *_usb_match_anew), or another Device, binds it to the one chosen - also
    after a refused save;
  * "Custom..." as the bind IP with an empty box is refused, and the form shown again still
    has it: never saved as every interface;
  * another mode or protocol: a setting of the hidden blocks that can't apply is reset with
    a word about it in the notice (TLS for UDP, Sparkplug B and the poll points without the
    Modbus protocol, several connections for RFC 2217, the points of a serial bridge), never
    refused for a setting the form does not show;
  * a refused switch (nothing saved) and back: the poll points are still there;
  * a unit id twice in the Modbus unit map is refused;
  * a number field that is not one is named by its label, in the page's language.

Run: python3 tests/web/test_mapping_form_edits.py
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, header
from tests._formsubmit import Form, _option_value, _options

from ser2netweb.engine import serial_io
from ser2netweb.web import auth

HASH = auth.hash_password("edits-pass-1")
CSRF = "csrf-edits-1"
USERS = [{"username": "op", "password_hash": HASH, "role": "operator"},
         {"username": "admin", "password_hash": HASH, "role": "admin"}]


def adapter(device: str, serial: str | None, vid: str = "0403", pid: str = "6001",
            location: str | None = None) -> dict:
    """A USB serial adapter as engine/portlist.py lists it."""
    return {"device": device, "description": "USB UART", "vid": vid, "pid": pid,
            "serial_number": serial, "location": location, "manufacturer": "", "by_id": None,
            "by_path": None, "hardware": True, "ambiguous": False, "same_identity": []}


class Editor:
    """An operator's browser on the mapping form of a running app; `ports`: the serial ports
    of this machine now."""

    def __init__(self, a: App, ports: list | None = None, lang: str = "en") -> None:
        self.a, self.ports = a, ports or []
        u = a.state.config.get_user("op")
        token = auth.issue_session(a.state.config.secret_key, 3600, "op", u.pwd_version)
        self.cookie = f"ser2net_csrf={CSRF}; ser2net_lang={lang}; ser2net_session={token}"

    def _call(self, method: str, path: str, body: bytes | None = None):
        async def current():
            return self.ports
        headers = {"Cookie": self.cookie, "X-CSRF-Token": CSRF, "HX-Request": "true",
                   "Content-Type": "application/x-www-form-urlencoded"}
        with mock.patch.object(self.a.state.ports, "current", current), \
                mock.patch.object(self.a.state.ports, "get", lambda: self.ports):
            return self.a.call(method, path, headers=headers, raw_body=body)

    def open(self, mid: str) -> Form:
        """The edit form of a mapping, as the browser shows it."""
        st, _h, page = self._call("GET", f"/api/mappings/{mid}/form")
        assert st == 200, (st, page[:200])
        return Form(page).run_app_js()

    def post(self, form: Form, **changed: str) -> "Answer":
        """The form submitted (a browser must accept it), some fields changed; None: a field
        that is not posted (an unticked box)."""
        assert not form.invalid(), form.invalid()
        fields = {**dict(form.data()), **changed}
        body = urllib.parse.urlencode({k: v for k, v in fields.items() if v is not None})
        return Answer(*self._call("POST", "/api/mappings/save", body.encode()))

    def stored(self, mid: str):
        return self.a.state.config.get_mapping(mid)


class Answer:
    """What a save answered: `said` is its notice, or the refused form's error."""

    def __init__(self, status: int, headers: list, body: str) -> None:
        self.status, self.body = status, body
        note = json.loads(urllib.parse.unquote(header(headers, "x-notice") or "{}"))
        error = re.search(r'<div class="banner error"[^>]*>(.*?)</div>', body, re.S)
        self.kind = note.get("kind", "")
        self.said = note.get("text", "") or html.unescape(error.group(1) if error else body[:200])

    def form(self) -> Form:
        """The form shown again."""
        assert self.status == 400, (self.status, self.said)
        return Form(self.body).run_app_js()


def pick(form: Form, name: str, value: str) -> None:
    """Choose an option as a user does (static/app.js shows and hides the blocks)."""
    sel = form.form.query_name(name)
    form.selected[id(sel)] = next(o for o in _options(sel) if _option_value(o) == value)
    form.run_app_js()


def value(form: Form, name: str) -> str:
    return form.value(form.form.query_name(name))


def mapping(mid: str, name: str, port: str = "/dev/ttyS9", **sections) -> dict:
    return {"id": mid, "name": name, "enabled": False,
            "serial": {"port": port, **sections.pop("serial", {})},
            "network": {"port": 4001, "bind_ip": "127.0.0.1", **sections.pop("network", {})},
            **sections}


# ---------------------------------------------------------------- the USB identity
PLC_A = {"vid": "0403", "pid": "6001", "serial_number": "PLC-A"}
PLC_B = {"vid": "0403", "pid": "6001", "serial_number": "PLC-B"}


def opens(ed: Editor, mid: str) -> str:
    """The device the engine opens for the mapping with the ports there are now."""
    try:
        return serial_io.resolve(ed.stored(mid).serial, ed.ports)[0]
    except serial_io.ForeignDevice:
        return "another device: not opened"


def test_usb_binding_survives_an_edit() -> None:
    press = mapping("pressa", "press A", "/dev/ttyUSB0", serial={"match": PLC_A})
    swapped = [adapter("/dev/ttyUSB0", "PLC-B"), adapter("/dev/ttyUSB1", "PLC-A")]
    with App({"users": USERS, "mappings": [press]}) as a:
        ed = Editor(a, swapped)
        assert opens(ed, "pressa") == "/dev/ttyUSB1", "the engine follows the adapter"
        # an unrelated edit, and Apply with nothing changed
        for change in ({"network_allowed_client_ips": "192.168.1.0/24"}, {}):
            r = ed.post(ed.open("pressa"), **change)
            assert r.status == 200, r.said
            assert ed.stored("pressa").serial.match == PLC_A, ed.stored("pressa").serial.match
            assert opens(ed, "pressa") == "/dev/ttyUSB1"
        # the form names the adapter that is opened
        page = html.unescape(ed.open("pressa").form.text())
        assert "/dev/ttyUSB1" in page and "0403:6001 [PLC-A]" in page, "where the bound one is"
        # the bound adapter is away and its name is another make's
        ed.ports = [adapter("/dev/ttyUSB0", None, "1a86", "7523")]
        assert opens(ed, "pressa") == "another device: not opened"
        page = html.unescape(ed.open("pressa").form.text())
        assert "1a86:7523" in page and "tick it again" in page, "what to do is said"
        assert ed.post(ed.open("pressa"), name="press A (hall 2)").status == 200
        assert opens(ed, "pressa") == "another device: not opened"
        # another Device chosen: bound to that one
        ed.ports = swapped
        r = ed.post(ed.open("pressa"), serial_port="/dev/ttyUSB1")
        assert r.status == 200 and ed.stored("pressa").serial.port == "/dev/ttyUSB1", r.said
        assert ed.stored("pressa").serial.match == PLC_A
        # unticked, applied, ticked, applied (an older node's form too): the one there now
        assert ed.post(ed.open("pressa"), serial_usb_match=None).status == 200
        assert ed.stored("pressa").serial.match == {}
        assert ed.post(ed.open("pressa"), serial_port="/dev/ttyUSB0",
                       serial_usb_match="on").status == 200
        assert ed.stored("pressa").serial.match == PLC_B
    print("USB identity: an unrelated edit keeps the bound adapter (names swapped, unplugged "
          "with the name taken); another Device or the box ticked later binds  OK")


def test_usb_box_ticked_anew() -> None:
    press = mapping("pressa", "press A", "/dev/ttyUSB0", serial={"match": PLC_A})
    with App({"users": USERS, "mappings": [press]}) as a:
        ed = Editor(a, [adapter("/dev/ttyUSB0", "PLC-B")])
        form = ed.open("pressa")
        assert value(form, "serial_usb_match_anew") == "", "not set until the box changes"
        # ticked anew, but the save is refused for something else: the form shown again
        # still knows it
        r = ed.post(form, serial_usb_match_anew="1", name="")
        assert r.status == 400 and ed.stored("pressa").serial.match == PLC_A
        again = r.form()
        assert value(again, "serial_usb_match_anew") == "1"
        again.form.query_name("name").attrs["value"] = "press A"
        r = ed.post(again)
        assert r.status == 200 and ed.stored("pressa").serial.match == PLC_B, r.said
        assert value(ed.open("pressa"), "serial_usb_match_anew") == ""
    print("USB identity: the box ticked anew binds to the adapter there now, also after a "
          "refused save  OK")


# ---------------------------------------------------------------- the bind IP
def test_blank_custom_bind_ip() -> None:
    with App({"users": USERS, "mappings": [mapping("loop", "scale")]}) as a:
        ed = Editor(a)
        form = ed.open("loop")
        pick(form, "network_bind_ip", "custom")
        assert form.invalid() == ["network_bind_ip_custom: required"], form.invalid()
        # a client that does not check it (a script, an older node's form)
        fields = {**dict(form.data()), "network_bind_ip_custom": " "}
        form.form.query_name("network_bind_ip_custom").attrs["value"] = "10.0.0.5"
        r = ed.post(form, **fields)
        assert r.status == 400 and r.said.startswith("Bind IP: "), (r.status, r.said)
        assert ed.stored("loop").network.bind_ip == "127.0.0.1"
        again = r.form()
        assert value(again, "network_bind_ip") == "custom", "still the choice made"
        assert again.invalid() == ["network_bind_ip_custom: required"], again.invalid()
        # an address in the box is taken as before
        again.form.query_name("network_bind_ip_custom").attrs["value"] = "127.0.0.2"
        assert ed.post(again).status == 200
        assert ed.stored("loop").network.bind_ip == "127.0.0.2"
    print("bind IP: “Custom…” left blank is refused, never saved as every interface  OK")


# ---------------------------------------------------------------- another mode or protocol
POINTS = [{"name": f"p{i}", "unit": 1, "fn": 3, "address": i} for i in range(40)]
MQTT = {"enabled": True, "host": "broker.example", "base_topic": "s2n/plc"}
GATEWAY = {"protocol": "modbus", "max_connections": 4}


def test_switch_resets_what_cannot_apply() -> None:
    from tests._form_cases import TLS_FILE
    tls = {"tls": True, "tls_cert": TLS_FILE, "tls_key": TLS_FILE}
    cases = [
        # (the mapping, what is chosen, what else is typed, (path, value) after it, said)
        (mapping("m", "T", network=tls), [("network_mode", "udp")], {},
         [("network.mode", "udp"), ("network.tls", False), ("network.tls_cert", TLS_FILE)],
         ["TLS is off now"]),
        (mapping("m", "PLC", network=GATEWAY, mqtt={**MQTT, "payload_format": "sparkplug_b",
                                                    "sparkplug_group_id": "plant"},
                 modbus_poll={"points": POINTS}), [("network_protocol", "raw")], {},
         [("network.protocol", "raw"), ("mqtt.payload_format", "plain"),
          ("mqtt.sparkplug_group_id", "plant"), ("mqtt.enabled", True),
          ("modbus_poll.points", [])],
         ["The MQTT payload format is plain now", "40 Modbus poll points were removed"]),
        (mapping("m", "M", network={"max_connections": 4}),
         [("network_mode", "client"), ("network_protocol", "rfc2217")],
         {"network_remote_host": "10.0.0.9", "network_remote_port": "2217"},
         [("network.protocol", "rfc2217"), ("network.max_connections", 1)],
         ["Max connections is 1 now"]),
        (mapping("m", "PLC", network=GATEWAY, mqtt=MQTT, modbus_poll={"points": POINTS[:1]}),
         [("kind", "serialbridge")], {"serial_b_port": "/dev/ttyS8"},
         [("kind", "serialbridge"), ("modbus_poll.points", []), ("network.protocol", "modbus")],
         ["1 Modbus poll point was removed"]),
        (mapping("m", "PLC", network=GATEWAY, mqtt={**MQTT, "payload_format": "sparkplug_b",
                                                    "sparkplug_group_id": "plant"},
                 modbus_poll={"points": POINTS[:1]}),
         [("kind", "serialbridge")], {"serial_b_port": "/dev/ttyS8"},
         [("kind", "serialbridge"), ("mqtt.payload_format", "plain"), ("modbus_poll.points", [])],
         ["The MQTT payload format is plain now", "1 Modbus poll point was removed"]),
        (mapping("m", "PLC", network=GATEWAY, mqtt=MQTT, modbus_poll={"points": POINTS}),
         [("network_protocol", "telnet")], {},
         [("network.protocol", "telnet"), ("modbus_poll.points", []), ("mqtt.host", MQTT["host"])],
         ["40 Modbus poll points were removed"]),
    ]
    for stored, chosen, typed, after, said in cases:
        with App({"users": USERS, "mappings": [stored]}) as a:
            ed = Editor(a)
            form = ed.open("m")
            for name, option in chosen:
                pick(form, name, option)
            for name, text in typed.items():
                form.form.query_name(name).attrs["value"] = text
            r = ed.post(form, **typed)   # (serial_b_port: typed as another device path)
            assert r.status == 200, (chosen, r.said)
            now = ed.stored("m").to_dict()
            for path, want in after:
                got = now
                for key in path.split("."):
                    got = got[key]
                assert got == want, (chosen, path, got)
            assert r.kind == "warn" and all(s in r.said for s in said), (chosen, r.kind, r.said)
            # said once: the same form applied again has nothing to add
            r = ed.post(ed.open("m"))
            assert r.status == 200 and not any(s in r.said for s in said), r.said
    print(f"{len(cases)} switches of mode, protocol or type: saved, what can't apply is reset "
          "and said in the notice  OK")


def test_refused_switch_keeps_the_points() -> None:
    for fmt, protocol in (("plain", "rfc2217"), ("sparkplug_b", "raw")):
        gateway = mapping("gw", "PLC", network=GATEWAY, mqtt={**MQTT, "payload_format": fmt},
                          modbus_poll={"interval_s": 2.0, "points": POINTS})
        with App({"users": USERS, "mappings": [gateway]}) as a:
            ed = Editor(a)
            was = ed.stored("gw").to_dict()
            form = ed.open("gw")
            pick(form, "network_protocol", protocol)
            # (RFC 2217 with 4 connections is refused; raw is refused for its empty name)
            r = ed.post(form, **({} if protocol == "rfc2217" else {"name": ""}))
            assert r.status == 400 and ed.stored("gw").to_dict() == was, r.said
            again = r.form()
            assert len(json.loads(value(again, "modbus_points") or "[]")) == 40, "the points box"
            pick(again, "network_protocol", "modbus")
            again.form.query_name("name").attrs["value"] = "PLC"
            r = ed.post(again)
            assert r.status == 200 and r.kind == "ok", (r.status, r.said)
            assert ed.stored("gw").to_dict() == was, "as before the refused switch"
    print("a refused switch of a Modbus gateway's protocol, and back: every poll point is "
          "still there  OK")


# ---------------------------------------------------------------- values
def test_unit_map_ids_once() -> None:
    with App({"users": USERS, "mappings": [mapping("gw", "PLC", network=GATEWAY)]}) as a:
        ed = Editor(a)
        r = ed.post(ed.open("gw"), opt_modbus_unit_map="255=1, 0=3, 255=2")
        assert r.status == 400 and "255" in r.said and "0=" not in r.said, (r.status, r.said)
        assert ed.stored("gw").options.modbus_unit_map == {}
        r = ed.post(ed.open("gw"), opt_modbus_unit_map="255=1, 0=3 255=1")   # (no contradiction)
        assert r.status == 200 and ed.stored("gw").options.modbus_unit_map == {"255": 1, "0": 3}
    print("unit map: one id sent to two units is refused, naming it  OK")


def test_number_fields_named_by_their_label() -> None:
    """Every number field a save checks is named as the form names it (Turkish page)."""
    from ser2netweb import i18n
    from ser2netweb.web.routes import forms
    from tests import _form_cases as sinks
    asked: set[str] = set()
    real = forms._num

    def recording(form, name, default, *, strict, cast=int):
        if strict:
            asked.add(name)
        return real(form, name, default, strict=strict, cast=cast)

    maps = [dict(m, enabled=False) for m in sinks.mappings()]
    with App({"users": USERS, "mappings": maps}) as a:
        ed = Editor(a, lang="tr")
        with mock.patch.object(forms, "_num", recording):
            for m in maps:
                r = ed.post(ed.open(m["id"]))
                assert r.status == 200, (m["name"], r.said)
        assert len(asked) >= 30 and "opt_no_data_alarm_s" in asked, sorted(asked)
        lang = i18n.set_language("tr")
        try:
            raw = sorted(n for n in asked if re.search(r"[a-z]+_[a-z]+", forms._field_label(n)))
        finally:
            i18n.reset(lang)
        assert not raw, f"named by the form field, not by its label: {raw}"
        # (a browser takes 1e3 for a whole number)
        r = ed.post(ed.open(maps[0]["id"]), opt_no_data_alarm_s="1e3")
        assert r.status == 400 and r.said == "Veri yok alarmı (sn): bir tam sayı gir.", r.said
    print(f"{len(asked)} number fields: a value that is no number is refused with the "
          "field's label  OK")


def main() -> None:
    test_usb_binding_survives_an_edit()
    test_usb_box_ticked_anew()
    test_blank_custom_bind_ip()
    test_switch_resets_what_cannot_apply()
    test_refused_switch_keeps_the_points()
    test_unit_map_ids_once()
    test_number_fields_named_by_their_label()
    print("\nPASS: edits through the mapping form")


if __name__ == "__main__":
    main()
