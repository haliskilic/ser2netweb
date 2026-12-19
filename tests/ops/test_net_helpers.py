"""The small network helpers of the bridges, on every platform's path
(ser2netweb/engine/sockopts.py, netinfo.py, bindhint.py, netguard.py).

Each OS takes a different branch of these helpers; the paths the test machine does not
take itself are driven with stand-in sockets, socket modules and resource modules, so CI's
Linux and Windows runners check all of them:
  * TCP keepalive: Linux's options with TCP_USER_TIMEOUT (only while it is shorter than the
    kernel's own give-up time), macOS's TCP_KEEPALIVE name, older Windows' ioctl (on the
    socket, on the real socket behind asyncio's wrapper, or on a duplicate it closes); a
    refused probe count is ignored, a refused SO_KEEPALIVE is reported, never raised;
    end_reads never raises;
  * the bind-IP pickers without psutil, with a psutil that fails, with a host name that
    can't be resolved; temporary IPv6 addresses left out (a damaged list is no failure);
    IPv6 off where the machine can't make IPv6 sockets; an address on two interfaces
    listed once;
  * the low-port hint where /proc can't be read, root, the capability bits;
  * the open-file limit: unlimited, a raise refused (said, not raised), setrlimit where
    prlimit is missing, Windows (no limit); a budget that can't count its files admits;
  * the TLS handshake queue: a waiter that closed is told so, no room means nobody moves;
  * reserved addresses: sockets that can't say their address are skipped, names that are
    no IP compare as text; a TLS handshake on a connection that went away ends quietly.

Run: python3 tests/ops/test_net_helpers.py
"""
import asyncio
import errno
import os
import socket
import sys
import tempfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the checkout and ./lib on sys.path)

from ser2netweb.config import NetworkSettings
from ser2netweb.engine import bindhint, netguard, netinfo, sockopts


# --------------------------------------------------------------------------- sockopts
class OptSock:
    """A socket that records setsockopt / ioctl calls; ``refuse``: option -> error."""

    def __init__(self, refuse=None, ioctl=True):
        self.opts = []
        self.ioctls = []
        self.refuse = refuse or {}
        self.closed = False
        if ioctl:
            self.ioctl = self._ioctl

    def setsockopt(self, level, opt, value):
        if opt in self.refuse:
            raise self.refuse[opt]
        self.opts.append((level, opt, value))

    def _ioctl(self, code, value):
        self.ioctls.append((code, value))

    def dup(self):
        dup = OptSock()
        self.dup_made = dup
        return dup

    def close(self):
        self.closed = True


def fake_socket(**names):
    """A socket module with SOL_SOCKET / SO_KEEPALIVE / IPPROTO_TCP and ``names``."""
    base = dict(SOL_SOCKET=1, SO_KEEPALIVE=9, IPPROTO_TCP=6)
    base.update(names)
    return SimpleNamespace(**base)


def test_keepalive_linux_options():
    sock = OptSock()
    linux = fake_socket(TCP_KEEPIDLE=4, TCP_KEEPINTVL=5, TCP_KEEPCNT=6, TCP_USER_TIMEOUT=18)
    with mock.patch.object(sockopts, "socket", linux), \
            mock.patch.object(sockopts, "sys", SimpleNamespace(platform="linux")):
        sockopts.enable_keepalive(sock, 60, 10, 5)
        assert sock.opts == [(1, 9, 1), (6, 4, 60), (6, 5, 10), (6, 6, 5), (6, 18, 110_000)], \
            sock.opts
        # past the kernel's own give-up time for data in flight: no TCP_USER_TIMEOUT
        long = OptSock()
        sockopts.enable_keepalive(long, 600, 60, 9)
        assert [o for _l, o, _v in long.opts] == [9, 4, 5, 6], long.opts
        # a kernel that refuses the probe count (or has no TCP_USER_TIMEOUT): still on
        old = OptSock(refuse={6: OSError(errno.ENOPROTOOPT, "Protocol not available"),
                              18: OverflowError("too big")})
        sockopts.enable_keepalive(old, 60, 10, 5)
        assert old.opts == [(1, 9, 1), (6, 4, 60), (6, 5, 10)], old.opts
    with mock.patch.object(sockopts, "socket", linux), \
            mock.patch.object(sockopts, "sys", SimpleNamespace(platform="win32")):
        win10 = OptSock()
        sockopts.enable_keepalive(win10, 60, 10, 5)
        assert [o for _l, o, _v in win10.opts] == [9, 4, 5, 6], \
            "TCP_USER_TIMEOUT is Linux's only"
    print("keepalive (Linux / Windows 10): idle, interval, count, TCP_USER_TIMEOUT only while "
          "shorter than the kernel's; a refused optional one is skipped  OK")


def test_keepalive_macos_name():
    sock = OptSock()
    mac = fake_socket(TCP_KEEPALIVE=0x10, TCP_KEEPINTVL=0x101, TCP_KEEPCNT=0x102)
    with mock.patch.object(sockopts, "socket", mac), \
            mock.patch.object(sockopts, "sys", SimpleNamespace(platform="darwin")):
        sockopts.enable_keepalive(sock, 30, 5, 3)
    assert sock.opts == [(1, 9, 1), (6, 0x10, 30), (6, 0x101, 5), (6, 0x102, 3)], sock.opts
    # TCP_KEEPALIVE is macOS's name only: elsewhere a socket module without TCP_KEEPIDLE
    # and without the ioctl gets SO_KEEPALIVE alone
    other = OptSock()
    with mock.patch.object(sockopts, "socket", mac), \
            mock.patch.object(sockopts, "sys", SimpleNamespace(platform="sunos5")):
        sockopts.enable_keepalive(other, 30, 5, 3)
    assert other.opts == [(1, 9, 1)], other.opts
    print("keepalive (macOS): its TCP_KEEPALIVE is the idle time  OK")


def test_keepalive_old_windows_ioctl():
    old_win = fake_socket(SIO_KEEPALIVE_VALS=0x98000004)
    with mock.patch.object(sockopts, "socket", old_win), \
            mock.patch.object(sockopts, "sys", SimpleNamespace(platform="win32")):
        plain = OptSock()  # a socket.socket: has ioctl itself
        sockopts.enable_keepalive(plain, 60, 10, 5)
        assert plain.opts == [(1, 9, 1)]
        assert plain.ioctls == [(0x98000004, (1, 60_000, 10_000))], plain.ioctls
        # asyncio's TransportSocket has no ioctl: the real socket behind it gets it
        real = OptSock()
        wrapped = OptSock(ioctl=False)
        wrapped._sock = real
        sockopts.enable_keepalive(wrapped, 7, 2, 5)
        assert real.ioctls == [(0x98000004, (1, 7000, 2000))] and wrapped.opts == [(1, 9, 1)]
        # neither: a duplicate handle shares the socket, and is closed again
        bare = OptSock(ioctl=False)
        sockopts.enable_keepalive(bare, 7, 2, 5)
        assert bare.dup_made.ioctls == [(0x98000004, (1, 7000, 2000))]
        assert bare.dup_made.closed and not bare.closed
        # the duplicate is closed when the ioctl fails too, and the failure is raised
        dup = SimpleNamespace(ioctl=mock.Mock(side_effect=OSError(errno.EINVAL, "bad")),
                              close=mock.Mock())
        failing = OptSock(ioctl=False)
        failing.dup = lambda: dup
        try:
            sockopts.enable_keepalive(failing, 7, 2, 5)
        except OSError:
            pass
        else:
            raise AssertionError("a refused ioctl must be raised to apply_keepalive")
        assert dup.close.called, "the duplicate must be closed after a failed ioctl"
    print("keepalive (Windows before 10 1709): SIO_KEEPALIVE_VALS in ms on the socket, the "
          "real socket behind asyncio's, or a duplicate that is closed again  OK")


def test_apply_keepalive_never_raises():
    on = NetworkSettings(tcp_keepalive=True, keepalive_idle_s=60, keepalive_interval_s=10,
                         keepalive_count=5)
    off = NetworkSettings(tcp_keepalive=False)
    no_sock = SimpleNamespace(get_extra_info=lambda name: None)
    assert sockopts.apply_keepalive(no_sock, off) is None, "off: nothing to do"
    assert sockopts.apply_keepalive(no_sock, on) == "no underlying socket"
    refusing = OptSock(refuse={socket.SO_KEEPALIVE: OSError(errno.EBADF, "Bad file")})
    why = sockopts.apply_keepalive(SimpleNamespace(get_extra_info=lambda name: refusing), on)
    assert why.startswith("OSError: ") and "Bad file" in why, why
    assert sockopts.describe(off) == "keepalive off"
    assert sockopts.describe(on) == "keepalive 60s/10sx5", sockopts.describe(on)
    # a real connected socket: SO_KEEPALIVE is on afterwards
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.create_connection(srv.getsockname())
    acc, _ = srv.accept()
    try:
        assert sockopts.apply_keepalive(SimpleNamespace(get_extra_info=lambda n: cli), on) is None
        assert cli.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0
        if sys.platform.startswith("linux"):
            assert cli.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 60
    finally:
        for s in (cli, acc, srv):
            s.close()
    print("apply_keepalive: off, no socket, a refusal -> a reason (never raised); a real "
          "socket gets SO_KEEPALIVE  OK")


def test_end_reads_never_raises():
    sockopts.end_reads(None)
    s = socket.socket()  # not connected: shutdown() fails with ENOTCONN, swallowed
    try:
        sockopts.end_reads(s)
    finally:
        s.close()
    closed = socket.socket()
    closed.close()
    sockopts.end_reads(closed)  # a closed one: EBADF, swallowed too
    a, b = socket.socketpair()
    try:
        sockopts.end_reads(a)
        if os.name == "posix":  # (Windows: a read after SHUT_RDWR fails instead)
            a.settimeout(2)
            assert a.recv(10) == b"", "a read of a socket whose reads were ended sees the end"
    finally:
        a.close()
        b.close()
    print("end_reads: None, unconnected and closed sockets are no error; a read sees the end  OK")


# --------------------------------------------------------------------------- netinfo
class BrokenPsutil:
    def net_if_stats(self):
        return {}

    def net_if_addrs(self):
        raise RuntimeError("psutil failed")


def test_nic_addresses_fallbacks():
    host = ("box", [], ["127.0.1.1", "192.0.2.5", "198.51.100.9"])
    for ps in (None, BrokenPsutil()):
        with mock.patch.object(netinfo, "psutil", ps), \
                mock.patch.object(socket, "gethostbyname_ex", return_value=host):
            assert netinfo._nic_addresses() == [("", "192.0.2.5"), ("", "198.51.100.9")]
            assert netinfo.own_ipv4() == ["192.0.2.5", "198.51.100.9"]
        with mock.patch.object(netinfo, "psutil", ps), \
                mock.patch.object(socket, "gethostbyname_ex",
                                  side_effect=socket.gaierror(-2, "Name or service not known")):
            assert netinfo._nic_addresses() == [], "an unresolvable host name: no address"
    print("IPv4 addresses without psutil / with a failing one: the host name's, loopback "
          "left out; none when the name can't be resolved  OK")


def test_nic_addresses6_fallbacks():
    folder = tempfile.mkdtemp(prefix="s2n_netinfo_")
    inet6 = os.path.join(folder, "if_inet6")
    # 2001:db8::7 temporary (flag 0x01), then a damaged line
    with open(inet6, "w", encoding="ascii") as fh:
        fh.write("20010db8000000000000000000000007 02 40 00 01     eth0\n")
        fh.write("zz 02 40 00 zz eth0\n")
    infos = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (addr, 0, 0, 0)) for addr in
             ("2001:db8::5", "2001:db8::7", "fe80::1%eth0", "::1", "ff02::1", "::ffff:192.0.2.1",
              "2001:db8::5")]
    try:
        with mock.patch.object(netinfo, "_IF_INET6", inet6):
            assert netinfo._skipped_ipv6() == {"2001:db8::7"}, "a damaged line ends the read"
            for ps in (None, BrokenPsutil()):
                with mock.patch.object(netinfo, "psutil", ps), \
                        mock.patch.object(socket, "getaddrinfo", return_value=infos):
                    got = netinfo._nic_addresses6()
                assert got == [("", "2001:db8::5"), ("", "2001:db8::5")], got
                with mock.patch.object(netinfo, "psutil", ps), \
                        mock.patch.object(socket, "getaddrinfo",
                                          side_effect=socket.gaierror(-2, "unknown")):
                    assert netinfo._nic_addresses6() == []
        with mock.patch.object(netinfo, "_IF_INET6", os.path.join(folder, "missing")):
            assert netinfo._skipped_ipv6() == set(), "no list (not Linux): nothing skipped"
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
    assert not netinfo._usable_ipv6("not-an-address")
    print("IPv6 addresses without psutil: the host name's usable ones, temporary ones left "
          "out, a damaged or missing list no failure  OK")


def test_ipv6_available():
    netinfo.ipv6_available.cache_clear()
    try:
        with mock.patch.object(socket, "has_ipv6", False):
            assert netinfo.ipv6_available() is False
        netinfo.ipv6_available.cache_clear()

        def no_v6(family, *args, **kwargs):
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        with mock.patch.object(socket, "has_ipv6", True), \
                mock.patch.object(socket, "socket", side_effect=no_v6):
            assert netinfo.ipv6_available() is False, "a kernel without IPv6: off"
    finally:
        netinfo.ipv6_available.cache_clear()
    print("IPv6 is offered only where an IPv6 socket can be made  OK")


def test_candidates_list_each_address_once():
    lan = [("eth0", "192.0.2.5"), ("br0", "192.0.2.5"), ("eth1", "198.51.100.9"),
           ("lo2", "127.0.0.1")]
    with mock.patch.object(netinfo, "ipv6_available", lambda: False), \
            mock.patch.object(netinfo, "_nic_addresses", lambda: lan), \
            mock.patch.object(netinfo, "primary_lan_ip", lambda family=None: "198.51.100.9"):
        items = netinfo.list_ip_candidates()
    values = [i["value"] for i in items]
    assert values == ["0.0.0.0", "127.0.0.1", "192.0.2.5", "198.51.100.9"], values
    assert "::" not in values and netinfo.BOTH_FAMILIES not in values
    labels = {i["value"]: i["label"] for i in items}
    assert labels["192.0.2.5"] == "br0 — 192.0.2.5", "the first interface (sorted) names it"
    assert labels["198.51.100.9"].endswith("(primary)"), labels
    print("bind-IP picker: an address on two interfaces once, loopback not again, IPv4 only "
          "without IPv6  OK")


# --------------------------------------------------------------------------- bindhint
def test_low_port_rules_without_proc():
    def unreadable(*a, **k):
        raise PermissionError(errno.EACCES, "Permission denied")
    with mock.patch.object(bindhint, "open", unreadable, create=True):
        assert bindhint.unprivileged_port_start() == 1024, "hidden /proc/sys: Linux's default"
    with mock.patch.object(bindhint, "_euid", lambda: 1000):
        with mock.patch.object(bindhint, "open", unreadable, create=True):
            assert bindhint.may_bind_low_ports() is False, "can't tell: not allowed"
        for capeff, allowed in (("0000000000000400", True), ("00000000a80425fb", True),
                                ("0000000000000000", False), ("zz", False)):
            status = f"Name:\tx\nCapEff:\t{capeff}\n"
            with mock.patch.object(bindhint, "open", mock.mock_open(read_data=status),
                                   create=True):
                assert bindhint.may_bind_low_ports() is allowed, (capeff, allowed)
        with mock.patch.object(bindhint, "open", mock.mock_open(read_data="Name:\tx\n"),
                               create=True):
            assert bindhint.may_bind_low_ports() is False, "no CapEff line"
    with mock.patch.object(bindhint, "_euid", lambda: 0):
        assert bindhint.may_bind_low_ports() is True, "root may"
    with mock.patch.object(bindhint, "open", mock.mock_open(read_data="80\n"), create=True):
        assert bindhint.unprivileged_port_start() == 80
    print("low ports: /proc unreadable -> 1024 and 'not allowed'; root; the capability bit  OK")


# --------------------------------------------------------------------------- netguard
class FakeResource:
    RLIMIT_NOFILE = 7
    RLIM_INFINITY = -1

    def __init__(self, soft, hard, prlimit=True, fail=None):
        self.limits = (soft, hard)
        self.fail = fail
        self.calls = []
        if prlimit:
            self.prlimit = self._prlimit

    def getrlimit(self, which):
        return self.limits

    def _prlimit(self, pid, which, limits):
        self.calls.append(("prlimit", limits))
        if self.fail:
            raise self.fail
        self.limits = limits

    def setrlimit(self, which, limits):
        self.calls.append(("setrlimit", limits))
        if self.fail:
            raise self.fail
        self.limits = limits


def test_fd_limits():
    res = FakeResource(1024, 4096, prlimit=False)
    with mock.patch.object(netguard, "_resource", lambda: res):
        line = netguard.raise_fd_limit()
        assert res.calls == [("setrlimit", (4096, 4096))], res.calls
        assert line == "open files: limit raised from 1024 to 4096 (hard limit 4096)", line
        assert netguard.fd_limit() == 4096
    refused = FakeResource(1024, FakeResource.RLIM_INFINITY,
                           fail=ValueError("not allowed to raise maximum limit"))
    with mock.patch.object(netguard, "_resource", lambda: refused):
        line = netguard.raise_fd_limit(target=8192)
        assert refused.calls == [("prlimit", (8192, -1))], refused.calls
        assert line == ("open files: limit 1024 (raising it to 8192 failed: not allowed to "
                        "raise maximum limit)"), line
        assert refused.limits == (1024, -1), "still the old limit"
    unlimited = FakeResource(FakeResource.RLIM_INFINITY, FakeResource.RLIM_INFINITY)
    with mock.patch.object(netguard, "_resource", lambda: unlimited):
        assert netguard.raise_fd_limit() == "open files: limit unlimited"
        assert netguard.fd_limit() is None, "unlimited: no limit to report"
        assert unlimited.calls == []
    with mock.patch.object(netguard, "_resource", lambda: None):  # Windows
        assert netguard.raise_fd_limit() == ""
        assert netguard.fd_limit() is None
        assert netguard.fd_budget_warning(SimpleNamespace(mappings=[])) == ""
    with mock.patch.dict(sys.modules, {"resource": None}):
        assert netguard._resource() is None, "no resource module (Windows)"
    print("open-file limit: raised with setrlimit where prlimit is missing, a refusal said "
          "(the limit kept), unlimited, Windows  OK")


def test_open_fds_and_budget_without_a_count():
    with mock.patch.object(netguard.os, "listdir", side_effect=OSError(errno.EACCES, "denied")):
        assert netguard.open_fds() is None, "neither /proc/self/fd nor /dev/fd: can't count"
    budget = netguard.Budget()
    with mock.patch.object(netguard, "fd_limit", lambda: 64), \
            mock.patch.object(netguard, "open_fds", lambda: None):
        for _ in range(100):
            assert budget.headroom() == "", "files that can't be counted refuse nobody"
    with mock.patch.object(netguard, "fd_limit", lambda: 64), \
            mock.patch.object(netguard, "open_fds", lambda: 40):
        fresh = netguard.Budget()
        assert fresh.headroom().startswith("40 of this process's 64 open files")
        assert fresh.refused == {"open_files": 1}
    print("open files that can't be counted: None, and no connection is refused for them  OK")


def test_refusal_log_reason_cap():
    lines = []
    log = netguard.RefusalLog(lines.append, interval=3600)
    for i in range(netguard.RefusalLog.MAX_REASONS):
        log(f"rejected 10.0.0.{i}: reason {i}")
    log("rejected 10.0.1.1: a new reason past the cap")
    log("rejected 10.0.1.2: another new reason")
    log("kicked 10.0.0.9")
    assert len(lines) == netguard.RefusalLog.MAX_REASONS + 2, len(lines)
    assert lines[-2] == "rejected 10.0.1.1: a new reason past the cap"
    assert lines[-1] == "kicked 10.0.0.9", "other lines pass as they are"
    print("refusal log: past its reasons the new ones share one limited line  OK")


class _T:
    def __init__(self):
        self.closing = False

    def is_closing(self):
        return self.closing


async def _handshake_queue():
    budget = netguard.Budget()
    budget.handshakes = netguard.Pool(total=1, per_ip=0)
    busy, gone, next_one = _T(), _T(), _T()
    budget.enter_handshake(busy, "10.0.0.1")
    budget.enter_handshake(gone, "10.0.0.2")
    budget.enter_handshake(next_one, "10.0.0.3")
    gone_turn = asyncio.ensure_future(budget.handshake_turn(gone))
    next_turn = asyncio.ensure_future(budget.handshake_turn(next_one))
    await asyncio.sleep(0)
    gone.closing = True
    other = _T()
    budget.handshakes.add(other, "10.0.0.9")  # the handshakes are still full: nobody moves
    budget.handshake_done(_T())
    assert await gone_turn is False, "a waiter that closed meanwhile gets no handshake"
    assert not next_turn.done(), "no room: the next one keeps waiting"
    budget.handshake_done(other)
    budget.handshake_done(busy)
    assert await asyncio.wait_for(next_turn, 2) is True
    assert budget.handshakes.members() == [next_one]


def test_handshake_queue():
    asyncio.run(_handshake_queue())
    print("TLS handshake queue: a waiter that closed is told so, nobody moves without room, "
          "the next one moves once there is  OK")


class _NoName:
    family = socket.AF_INET

    def getsockname(self):
        raise OSError(errno.EBADF, "Bad file descriptor")

    def fileno(self):
        return 5


def test_reserved_clash_skips_and_overlaps():
    assert netguard._overlaps("host-a", "host-a") and not netguard._overlaps("host-a", "host-b")
    assert netguard._overlaps("0.0.0.0", "192.0.2.1") and not netguard._overlaps(
        "192.0.2.2", "192.0.2.1")
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    port = held.getsockname()[1]
    nameless = _NoName()  # reserved, but can't say its address any more
    try:
        netguard.reserve([nameless, held], "the admin UI")
        assert netguard._reserved_clash([_NoName()]) == "", "a socket without a name: skipped"
        wildcard = SimpleNamespace(getsockname=lambda: ("0.0.0.0", port), family=socket.AF_INET)
        msg = netguard._reserved_clash([_NoName(), wildcard])
        assert msg == (f"error while attempting to bind on address 0.0.0.0:{port}: address "
                       f"already in use (the admin UI listens on 127.0.0.1:{port})"), msg
        other = SimpleNamespace(getsockname=lambda: ("127.0.0.2", port), family=socket.AF_INET)
        assert netguard._reserved_clash([other]) == "", "another address of the family"
        v6 = SimpleNamespace(getsockname=lambda: ("::", port, 0, 0), family=socket.AF_INET6)
        assert netguard._reserved_clash([v6]) == "", "another family"
    finally:
        held.close()
        netguard._reserved.pop(held, None)
        netguard._reserved.pop(nameless, None)
    print("reserved addresses: sockets without a name skipped, wildcard vs specific overlap, "
          "non-IP names compared as text  OK")


def test_takes_ipv4():
    s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        assert netguard._takes_ipv4(s4) is False, "no IPV6_V6ONLY on an IPv4 socket"
    finally:
        s4.close()
    assert netguard._takes_ipv4(SimpleNamespace()) is False
    print("_takes_ipv4: an IPv4 socket (no IPV6_V6ONLY) and a stand-in say no  OK")


async def _bind_errors():
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]
    try:
        try:
            await netguard.start_server(lambda r, w: None, "127.0.0.1", port)
        except netguard.BindError as e:
            assert e.errno is not None, "the OS's error number is kept"
        else:
            raise AssertionError("a taken port must raise BindError")
        # UDP: the bind fails (another UDP socket holds it, no SO_REUSEADDR)
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind(("127.0.0.1", 0))
        try:
            net = NetworkSettings(mode="udp", bind_ip="127.0.0.1", port=u.getsockname()[1])
            try:
                (await netguard.udp_socket(net)).close()
            except netguard.BindError:
                pass
            else:
                if os.name == "posix":
                    raise AssertionError("a taken UDP port must raise BindError")
        finally:
            u.close()
        # an address that is no IP (a host name in a hand-edited config): BindError too
        try:
            (await netguard.udp_socket(NetworkSettings(mode="udp", bind_ip="no-such.host",
                                                       port=port))).close()
        except netguard.BindError as e:
            assert e.errno is not None or str(e), e
        else:
            raise AssertionError("a bind address that is no IP must raise BindError")
    finally:
        holder.close()


def test_bind_errors():
    asyncio.run(_bind_errors())
    print("a taken TCP / UDP port: BindError (worth another try)  OK")


async def _tls_peer_gone():
    """start_tls when the connection is gone by the end of the handshake: False, closed."""
    closed = []
    transport = SimpleNamespace(close=lambda: closed.append(True))

    class Loop:
        async def start_tls(self, *a, **k):
            return SimpleNamespace(is_closing=lambda: True)  # gone by the handshake's end

    with mock.patch.object(asyncio, "get_running_loop", lambda: Loop()):
        ok = await netguard.start_tls(transport, object(), asyncio.Protocol())
    assert ok is False and closed == [True]
    closed.clear()

    class LoopNone:
        async def start_tls(self, *a, **k):
            return None

    with mock.patch.object(asyncio, "get_running_loop", lambda: LoopNone()):
        assert await netguard.start_tls(transport, object(), asyncio.Protocol()) is False
    assert closed == [True]


def test_tls_peer_gone():
    asyncio.run(_tls_peer_gone())
    print("a TLS handshake whose connection went away: False, the transport closed  OK")


def main():
    test_keepalive_linux_options()
    test_keepalive_macos_name()
    test_keepalive_old_windows_ioctl()
    test_apply_keepalive_never_raises()
    test_end_reads_never_raises()
    test_nic_addresses_fallbacks()
    test_nic_addresses6_fallbacks()
    test_ipv6_available()
    test_candidates_list_each_address_once()
    test_low_port_rules_without_proc()
    test_fd_limits()
    test_open_fds_and_budget_without_a_count()
    test_refusal_log_reason_cap()
    test_handshake_queue()
    test_reserved_clash_skips_and_overlaps()
    test_takes_ipv4()
    test_bind_errors()
    test_tls_peer_gone()
    print("\nPASS: network helpers on every platform's path")


if __name__ == "__main__":
    main()
