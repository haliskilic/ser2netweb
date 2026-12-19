"""The console's admin UI address picker (ser2netweb/console.py) with wrong answers.

test_console_port_picker.py checks the port-in-use parts; here what a person types:
  * a selection that is no number, out of range, or a custom IP that is not one: said
    and asked again; "C" + a valid IP takes it; the "IPv4 + IPv6" entry is stored as "";
  * a port that is no number or out of range: asked again; a port this account can't
    listen on (Linux, below ip_unprivileged_port_start) gets a note;
  * the last port has no next free one;
  * the --reconfigure hint for a frozen build and a named Windows service.

Run: python3 tests/ops/test_console_answers.py
"""
from __future__ import annotations

import builtins
import contextlib
import io
import os
import shlex
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import console, layout
from ser2netweb.config import AdminUI
from ser2netweb.engine import bindhint, netinfo

CANDIDATES = [{"label": "All interfaces (IPv4 + IPv6)", "value": netinfo.BOTH_FAMILIES},
              {"label": "Localhost (127.0.0.1)", "value": "127.0.0.1"}]


class Terminal:
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def isatty(self):
        return True

    def input(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"asked once more than expected: {prompt!r}")
        return self.answers.pop(0)


@contextlib.contextmanager
def terminal(answers, port_in_use=lambda ip, port: False):
    term = Terminal(answers)
    out = io.StringIO()
    real = (sys.stdin, builtins.input, netinfo.list_ip_candidates, console.port_in_use)
    sys.stdin, builtins.input = term, term.input
    netinfo.list_ip_candidates = lambda: list(CANDIDATES)
    console.port_in_use = port_in_use
    try:
        with contextlib.redirect_stdout(out):
            yield term, out
    finally:
        sys.stdin, builtins.input, netinfo.list_ip_candidates, console.port_in_use = real


def test_wrong_selections_are_asked_again():
    with terminal(["x", "0", "3", "c", "not-an-ip", "C", "127.0.0.1", ""]) as (term, out):
        ip, port = console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8765))
    assert (ip, port) == ("127.0.0.1", 8765), (ip, port)
    text = out.getvalue()
    assert text.count("Invalid selection, try again.") == 3, text
    assert "  1) All interfaces (IPv4 + IPv6)\n  2) Localhost (127.0.0.1)\n  C) Custom IP address" \
        in text, text
    # the custom IP that is no address: the reason, then the selection again
    assert "  Invalid bind IP: 'not-an-ip'.\n" in text, text
    assert term.prompts.count("  Enter custom IP: ") == 2, term.prompts
    assert term.prompts[-1] == "Web UI TCP port [8765]: ", term.prompts
    # loopback: no "reachable from the network" note
    assert "reachable from the network" not in text

    # the IPv4 + IPv6 entry: every interface, stored as "" (asyncio's every-family address)
    with terminal(["1", "8766"]) as (_term, out):
        ip, port = console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8765))
    assert (ip, port) == ("", 8766), (ip, port)
    assert "Configuration UI will listen on  http://*:8766\n" in out.getvalue(), out.getvalue()
    assert "NOTE: this is reachable from the network." in out.getvalue()
    print("selection: not a number / out of range / bad custom IP asked again; IPv4+IPv6 = \"\"  OK")


def test_wrong_ports_are_asked_again():
    with terminal(["2", "http", "0", "65536", "-1", " 8123 "]) as (term, out):
        ip, port = console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8765))
    assert (ip, port) == ("127.0.0.1", 8123), (ip, port)
    assert out.getvalue().count("Invalid port, try again.") == 4, out.getvalue()
    assert term.prompts.count("Web UI TCP port [8765]: ") == 5, term.prompts
    print("port: not a number / 0 / 65536 / negative asked again; spaces trimmed  OK")


def test_low_port_note():
    note = bindhint.admin_port_note(81)
    notes: list[str] = []
    with terminal(["2", "81"]) as (_term, out):
        ip, port = console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8765), notes)
    assert (ip, port) == ("127.0.0.1", 81)
    if note:
        assert f"  NOTE: {note.removeprefix('WARNING: ')}" in out.getvalue(), out.getvalue()
        print("port 81: this account can't listen there, the console says why  OK")
    else:
        assert "NOTE:" not in out.getvalue(), out.getvalue()
        print("SKIP: low-port note (this platform/account may listen below 1024)")
    assert notes == [], notes  # (a note for the start-up log only when the port is taken)

    # a taken port typed in: a note and a start-up warning
    with terminal(["2", "8124"], port_in_use=lambda ip, port: port == 8124) as (_term, out):
        console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8765), notes)
    assert "port 8124 on 127.0.0.1 is in use right now" in out.getvalue(), out.getvalue()
    assert notes == [console.in_use_warning("127.0.0.1", 8124)], notes


def test_no_port_after_the_last():
    assert console.next_free_port("127.0.0.1", 65535) is None
    # every candidate taken: none offered, the default kept and said so
    with terminal(["2", ""], port_in_use=lambda ip, port: True) as (term, out):
        ip, port = console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8765))
    assert port == 8765, port
    assert "Port 8765 on 127.0.0.1 is in use (another ser2netweb instance or another program?)." \
        in out.getvalue(), out.getvalue()
    assert term.prompts[-1] == "Web UI TCP port [8765]: "
    print("no free port after the last / all taken: the default is kept, said so  OK")


def test_reconfigure_hint_frozen_and_service():
    real_kind = layout.kind
    had = hasattr(sys, "frozen")
    old = getattr(sys, "frozen", None)
    layout.kind = lambda *a, **k: "source"
    sys.frozen = True
    try:
        kind, cmd = console.reconfigure_hint("/srv/ser2 net", environ={})
        q = (lambda s: f'"{s}"' if " " in s else s) if os.name == "nt" else shlex.quote
        assert (kind, cmd) == ("console", f"{q(sys.executable)} --reconfigure --data-dir "
                                          f"{q('/srv/ser2 net')}"), (kind, cmd)
        kind, cmd = console.reconfigure_hint("/x", service_name="line 2", environ={})
        assert (kind, cmd) == ("service", f"{q(sys.executable)} --install-service --reconfigure "
                                          f"--service-name {q('line 2')}"), (kind, cmd)
        for default in ("ser2netweb", "ser2net"):
            assert console.reconfigure_hint("/x", service_name=default, environ={})[1] \
                .endswith("--install-service --reconfigure")
        assert console.reconfigure_hint("/x", environ={"SER2NETWEB_BIND_IP": "0.0.0.0"}) == \
            ("env", "")
    finally:
        layout.kind = real_kind
        if had:
            sys.frozen = old
        else:
            del sys.frozen
    print("--reconfigure hint: a frozen build's executable, a named service quoted  OK")


def main():
    test_wrong_selections_are_asked_again()
    test_wrong_ports_are_asked_again()
    test_low_port_note()
    test_no_port_after_the_last()
    test_reconfigure_hint_frozen_and_service()
    print("\nPASS: console address picker answers")


if __name__ == "__main__":
    main()
