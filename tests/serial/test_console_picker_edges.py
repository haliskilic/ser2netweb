"""The first-start picker of the admin UI's address (ser2netweb/console.py) where the
answers are wrong, the machine says no, or the installation differs:

  * a selection that is not a number or out of range, and a port that is not a number or
    out of range, are asked again; a custom address (an invalid one asked again); the
    "every interface, IPv4 and IPv6" choice kept as ""; Enter keeps the address configured;
  * a port below the unprivileged range this account can't listen on is told (Linux);
  * port_in_use: an address family the machine doesn't have is not "in use";
    next_free_port: none free within the range it tries;
  * reconfigure_hint: the environment sets the address; pip / snap installs, a frozen
    build, a source checkout; the Windows service (its default names and another one);
    paths with spaces quoted for the shell (POSIX) or the Windows command line.

Run: python3 tests/serial/test_console_picker_edges.py
"""
from __future__ import annotations

import os
import shlex
import socket
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root and lib/ on sys.path)
from tests.serial.test_console_port_picker import Terminal, console_with

from ser2netweb import console, layout
from ser2netweb.config import AdminUI
from ser2netweb.engine import bindhint, netinfo


def test_wrong_answers():
    free = mock.patch.object(console, "port_in_use", lambda ip, port: False)
    term = Terminal(["x", "7", "0", "1", "http", "70000", "0", "8081"])
    with free, console_with(term, term) as out:
        assert console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8080), []) == \
            ("127.0.0.1", 8081)
    text = out.getvalue()
    assert text.count("Invalid selection, try again.") == 3, text
    assert text.count("Invalid port, try again.") == 3, text
    assert term.prompts.count("\nSelection [1-1 or C] (default 1): ") == 4, term.prompts
    # a custom address: an invalid one asked again
    term = Terminal(["c", "not-an-ip", "C", "127.0.0.1", ""])
    with free, console_with(term, term) as out:
        assert console.choose_admin_bind(None, []) == ("127.0.0.1", 8080)
    assert term.prompts.count("  Enter custom IP: ") == 2 and "Selection" in term.prompts[2]
    assert "listen on  http://127.0.0.1:8080" in out.getvalue()
    assert "reachable from the network" not in out.getvalue()
    # every interface of both families: stored as "", reachable from the network
    both = [{"label": "every interface (IPv4 + IPv6)", "value": netinfo.BOTH_FAMILIES}]
    term = Terminal(["1", "9090"])
    with free, console_with(term, term) as out, \
            mock.patch.object(netinfo, "list_ip_candidates", lambda: both):
        assert console.choose_admin_bind(None, []) == ("", 9090)
    assert "NOTE: this is reachable from the network" in out.getvalue(), out.getvalue()
    print("picker: selections and ports that are not numbers or out of range asked again; a "
          "custom address (an invalid one asked again); every interface kept as ''  OK")


def test_enter_keeps_the_address():
    items = [{"label": "All IPv4", "value": "0.0.0.0"},
             {"label": "All", "value": netinfo.BOTH_FAMILIES},
             {"label": "Localhost", "value": "127.0.0.1"}]
    free = mock.patch.object(console, "port_in_use", lambda ip, port: False)
    for ip, n in (("127.0.0.1", 3), ("0.0.0.0", 1), ("", 2), ("10.9.8.7", 4)):
        term = Terminal(["", "9090"])   # only the port is changed
        with free, console_with(term, term) as out, \
                mock.patch.object(netinfo, "list_ip_candidates", lambda: list(items)):
            got = console.choose_admin_bind(AdminUI(bind_ip=ip, port=8080), [])
        assert got == (ip, 9090), (got, ip)
        assert f"(default {n}): " in term.prompts[0], term.prompts
        assert ("(configured now)" in out.getvalue()) == (n == 4), out.getvalue()
        assert "You will set an admin password" not in out.getvalue(), out.getvalue()
    print("picker: Enter keeps the address configured, also one not in the list  OK")


def test_low_port_note():
    term = Terminal(["1", "80"])
    with mock.patch.object(console, "port_in_use", lambda ip, port: False), \
            mock.patch.object(bindhint, "may_bind_low_ports", lambda: False), \
            mock.patch.object(bindhint, "unprivileged_port_start", lambda: 1024), \
            console_with(term, term) as out:
        assert console.choose_admin_bind(AdminUI(bind_ip="127.0.0.1", port=8080), []) == \
            ("127.0.0.1", 80)
    text = out.getvalue()
    if sys.platform.startswith("linux"):
        assert "  NOTE: the admin UI port 80 is below 1024, which this account" in text, text
        assert "WARNING" not in text, text
    else:
        assert "below 1024" not in text, "only Linux keeps an account off low ports"
    print("picker: a port this account can't listen on is told (Linux)  OK")


def test_port_checks():
    real_socket = socket.socket

    def no_family(family, *args, **kw):
        if family == socket.AF_INET6:
            raise OSError("Address family not supported by protocol")
        return real_socket(family, *args, **kw)

    with mock.patch.object(console.socket, "socket", no_family):
        assert not console.port_in_use("::1", 8080), "no IPv6 here: not in use"
    with mock.patch.object(console, "port_in_use", lambda ip, port: True):
        assert console.next_free_port("127.0.0.1", 8080) is None
        assert console.next_free_port("127.0.0.1", 65530) is None, "never past 65535"
    tried = []
    with mock.patch.object(console, "port_in_use", lambda ip, port: tried.append(port) or True):
        console.next_free_port("127.0.0.1", 65530)
    assert tried == list(range(65531, 65536)), tried
    print("port checks: a missing address family is not 'in use'; no free port within the "
          "range tried (never past 65535)  OK")


def test_reconfigure_hint():
    env = {}
    assert console.reconfigure_hint("/d", environ={"SER2NETWEB_BIND_IP": " 0.0.0.0 "}) == \
        ("env", "")
    assert console.reconfigure_hint("/d", environ={"SER2NET_BIND_IP": "::"}) == ("env", "")
    for kind in (*layout.PIP_KINDS, layout.SNAP):
        with mock.patch.object(layout, "kind", lambda k=kind: k):
            assert console.reconfigure_hint("/var/lib/s2n", environ=env) == \
                ("console", "ser2netweb --reconfigure --data-dir /var/lib/s2n"), kind
            assert console.reconfigure_hint("/d", "ser2netweb", environ=env) == \
                ("service", "ser2netweb --install-service --reconfigure"), kind
            assert console.reconfigure_hint("/d", "ser2net", environ=env)[1].endswith(
                "--install-service --reconfigure"), "2.x's default service name"
    # a frozen build: its executable; POSIX quoting of paths with spaces
    had = hasattr(sys, "frozen")
    with mock.patch.object(layout, "kind", lambda: layout.STANDALONE), \
            mock.patch.object(sys, "executable", "/opt/my apps/ser2netweb"), \
            mock.patch.object(console.os, "name", "posix"):
        sys.frozen = True
        try:
            how, command = console.reconfigure_hint("/srv/s2n data", "lab bench", environ=env)
            assert how == "service" and shlex.split(command) == [
                "/opt/my apps/ser2netweb", "--install-service", "--reconfigure",
                "--service-name", "lab bench"], command
            how, command = console.reconfigure_hint("/srv/s2n data", environ=env)
            assert shlex.split(command) == ["/opt/my apps/ser2netweb", "--reconfigure",
                                            "--data-dir", "/srv/s2n data"], command
        finally:
            if not had:
                del sys.frozen
    # the Windows command line: double quotes around a path with spaces only
    with mock.patch.object(layout, "kind", lambda: layout.STANDALONE), \
            mock.patch.object(sys, "executable", r"C:\Program Files\ser2netweb\ser2netweb.exe"), \
            mock.patch.object(console.os, "name", "nt"):
        sys.frozen = True
        try:
            assert console.reconfigure_hint(r"C:\ProgramData\ser2netweb", "s2n-lab",
                                            environ=env) == (
                "service", r'"C:\Program Files\ser2netweb\ser2netweb.exe" --install-service '
                           r"--reconfigure --service-name s2n-lab")
        finally:
            if not had:
                del sys.frozen
    # a source checkout: this Python and ser2netweb.py next to the package
    with mock.patch.object(layout, "kind", lambda: layout.SOURCE):
        how, command = console.reconfigure_hint("/d", environ=env)
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(console.__file__))),
                          "ser2netweb.py")
    assert how == "console" and script in command and command.endswith(
        "--reconfigure --data-dir /d"), command
    print("reconfigure hint: the environment, pip / snap, a frozen build (POSIX and Windows "
          "quoting), a source checkout; the service's default and another name  OK")


def main():
    test_wrong_answers()
    test_enter_keeps_the_address()
    test_low_port_note()
    test_port_checks()
    test_reconfigure_hint()
    print("\nPASS: admin UI picker edges")


if __name__ == "__main__":
    main()
