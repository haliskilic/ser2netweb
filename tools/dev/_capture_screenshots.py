"""Developer helper: refresh docs/screenshots/* from the running UI via Playwright.

    pip install playwright && python -m playwright install chromium
    python tools/dev/_capture_screenshots.py [--lang en tr] [--out docs/screenshots]
                                             [--pages main can history bootenv console changes lab]
                                             [--as-version X.Y.Z]

Starts TWO ser2netweb nodes that share a cluster key, so the dashboard's LAN cluster panel
shows a real multi-host view, with demo mappings and accounts only (no real names,
addresses or devices: one mapping reads a socat PTY fed with made-up NMEA sentences, the
others are stopped). For each language (the English images in --out, the Turkish ones in
--out/tr for README.tr.md and docs/tr/REHBER.md) it captures the sign-in page, the dashboard,
the LAN cluster panel, a new mapping's form, the console in its hex view, Settings →
Notifications and the Fleet updates page — at 1280 px and device scale 1, panels as single elements, so they can be
read at README size and keep the repository small. --pages history takes the traffic
history: a Modbus gateway's History tab (its events, decoded) from a history written
before the node starts (made-up traffic of a made-up master), Settings → Traffic history,
its archive destinations (a folder under /var/tmp and an SFTP server that is never
contacted) and the History overview of both nodes. --pages bootenv: a console's
bootloader pane with the board's snapshots compared (opened with the row's Bootloader
button), the Bootloader part of the board's mapping form, and Settings → Bootloader
profiles, after a simulated U-Boot board (tests/_uboot_sim.py on a PTY) was read and given a
profile; --pages console: that board's console with its Commands panel and a sequence
run; --pages changes: the change history after two accounts saved a change each; --pages lab:
an assistant token's form and the list of them, the Assistants page while an assistant (this
script, over MCP) waits for a yes, that board's console and its row meanwhile. The default is
every page. --as-version shows that version in
the UI (screenshots taken before the release commit bumps ser2netweb/__init__.py). Needs
socat on PATH for the console (else that one is skipped). Run it where nothing else uses
the network, e.g. a throwaway network namespace. Not part of the app or the test suite.

The CAN pages (can-*.png, for docs/CAN.md and the READMEs) come from three CAN buses of
the first node on the simulated adapter (backend "sim", no hardware). "vehicle-bench" and
"peer-node" share one simulated bus and acknowledge each other's frames: vehicle-bench
plays the node BODY of a made-up DBC (the rest-bus simulation: a rolling counter and
checksum, a speed, a drive mode with value names, a climate message) while the script
moves the speed, and peer-node sends two periodic frames. "hil-rig" is alone on a
simulated bus of its own and runs only for its Diagnosis tab: nobody acknowledges its
frames. The shots: the CAN list, a bus's header with the Trace tab, its Identifiers,
Signals, Diagnosis and Bit timing tabs, and the bus form with the advanced bit timing (the
driver-test modes and TDC). --pages main or --pages can takes only those.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, ROOT)

from playwright.sync_api import sync_playwright

from ser2netweb.web.auth import hash_password

CLUSTER_KEY = "demo-cluster-key-0123456789"
PASSWORD = "demo-pass-123"  # noqa: S105  (the demo accounts' password)
# made-up GPS sentences for the console's hex view
NMEA = [b"$GPGGA,120000.00,4100.000,N,02900.000,E,1,08,0.9,40.0,M,36.0,M,,*4C\r\n",
        b"$GPRMC,120000.00,A,4100.000,N,02900.000,E,0.0,0.0,010126,,,A*6F\r\n"]


def free_port(kind=socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def users() -> list[dict]:
    h = hash_password(PASSWORD)
    return [{"username": name, "password_hash": h, "role": role, "pwd_version": 1}
            for name, role in (("admin", "admin"), ("operator1", "operator"),
                               ("viewer1", "viewer"))]


def demo_mappings(gps_device: str, mapping_port: int, board_device: str = "",
                  board_port: int = 0) -> list[dict]:
    return [
        {"id": PLC_1, "name": "PLC-1", "enabled": False,
         "serial": {"port": "COM3", "baudrate": 9600},
         "network": {"mode": "server", "protocol": "rfc2217", "bind_ip": "0.0.0.0",
                     "port": 4001}},
        {"id": SCALE_2, "name": "Scale-2", "enabled": False,
         "serial": {"port": "/dev/ttyUSB0", "baudrate": 19200},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "0.0.0.0", "port": 4002,
                     "max_connections": 4}},
        {"name": "GPS-roof", "enabled": bool(gps_device),
         "serial": {"port": gps_device or "/dev/ttyUSB1", "baudrate": 38400},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": mapping_port}},
        {"id": HISTORY_GW, "name": "Modbus-GW", "enabled": False,
         "serial": {"port": "/dev/ttyUSB2", "baudrate": 9600, "parity": "E"},
         "network": {"mode": "server", "protocol": "modbus", "bind_ip": "0.0.0.0", "port": 1502},
         "mqtt": {"enabled": True, "host": "broker.example.com", "base_topic": "plant/line1"},
         "modbus_poll": {"interval_s": 5, "points": [
             {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32"}]}},
        {"name": "Lab-bridge", "enabled": False, "kind": "serialbridge",
         "serial": {"port": "COM6", "baudrate": 115200},
         "serial_b": {"port": "COM7", "baudrate": 115200}},
        # the simulated U-Boot board (start_board): the console's commands, its bootloader pane
        {"id": BOARD, "name": "Board-07", "enabled": bool(board_device),
         "serial": {"port": board_device or "/dev/ttyUSB4", "baudrate": 115200},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": board_port or 4007},
         "options": {"line_actions": [
             {"name": "Reset", "steps": "dtr on, rts off, 100 ms, dtr off"}]}},
    ]


# three CAN buses of node a on the simulated adapter (fixed ids: the pages' addresses)
CAN_A, CAN_B, CAN_C = "c4a1e0b27f53", "8b1d5e62c9a0", "5e07d3a9b1f2"
CAN_DB = "body-demo.dbc"
# a made-up database: node BODY sends VehicleStatus (a rolling counter and a checksum, the
# speed, the drive mode with value names) and Climate; GATEWAY sends GatewayStatus
DEMO_DBC = """VERSION ""

NS_ :

BS_:

BU_: BODY GATEWAY

BO_ 256 VehicleStatus: 8 BODY
 SG_ Counter : 0|4@1+ (1,0) [0|15] "" GATEWAY
 SG_ Speed : 8|16@1+ (0.01,0) [0|300] "km/h" GATEWAY
 SG_ Mode : 24|3@1+ (1,0) [0|4] "" GATEWAY
 SG_ Crc : 56|8@1+ (1,0) [0|255] "" GATEWAY

BO_ 288 Climate: 4 BODY
 SG_ CabinTemp : 0|8@1+ (0.5,-40) [-40|87.5] "degC" GATEWAY
 SG_ Fan : 8|4@1+ (1,0) [0|15] "" GATEWAY

BO_ 801 GatewayStatus: 2 GATEWAY
 SG_ State : 0|2@1+ (1,0) [0|3] "" BODY
 SG_ Load : 8|8@1+ (0.5,0) [0|100] "%" BODY

BA_DEF_ BO_  "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_  "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 50;
BA_ "GenMsgCycleTime" BO_ 288 200;
BA_ "GenMsgCycleTime" BO_ 801 250;
VAL_ 256 Mode 0 "Park" 1 "Reverse" 2 "Neutral" 3 "Drive" 4 "Sport" ;
VAL_ 801 State 0 "Off" 1 "Starting" 2 "Online" 3 "Fault" ;
"""


def demo_can_buses() -> list[dict]:
    fd = {"bitrate": 500000, "fd": True, "data_bitrate": 2000000, "listen_only": False}
    return [
        {"id": CAN_A, "name": "vehicle-bench", "adapter": {"backend": "sim", "channel": "demo"},
         "bus": fd, "tx": {"enabled": True},
         "signals": {"databases": [CAN_DB], "simulate": ["BODY"], "autostart": True,
                     "start_values": {"VehicleStatus.Speed": 48.5, "VehicleStatus.Mode": "Drive",
                                      "Climate.CabinTemp": 18.5, "Climate.Fan": 3},
                     "e2e": [{"message": "VehicleStatus", "counter": "Counter",
                              "checksum": "Crc", "method": "crc8_sae_j1850"}]}},
        {"id": CAN_B, "name": "peer-node", "adapter": {"backend": "sim", "channel": "demo"},
         "bus": fd, "tx": {"enabled": True, "periodic": [
             {"id": "gwstatus", "can_id": "321", "data": "024A", "period_ms": 250},
             {"id": "gwclock", "can_id": "18FF50E5x", "data": "1F4000000A000000",
              "period_ms": 1000}]}},
        {"id": CAN_C, "name": "hil-rig", "enabled": False,
         "adapter": {"backend": "sim", "channel": "rig"},
         "bus": {"bitrate": 125000, "listen_only": False},
         "tx": {"enabled": True, "periodic": [
             {"id": "tester", "can_id": "7E0", "data": "0210030000000000", "period_ms": 100}]}},
    ]


# the mappings' ids (fixed: their histories' folders, the pages' addresses): the Modbus
# gateway (its History tab), two more lines with a history, the simulated board, node b's arm
HISTORY_GW, PLC_1, SCALE_2, BOARD, ROBOT_ARM = ("d3m0modbusgw", "d3m0plc1", "d3m0scale2",
                                                "d3m0board07", "d3m0robotarm")
MB = 1024 * 1024


def _clocked(start_s: float):
    """A wall clock for a history written before the node starts: from `start_s` seconds
    ago, 7 ms a call (the writer moves it on for the pauses between exchanges)."""
    clock = {"t": time.time_ns() - int(start_s * 10**9)}

    def wall() -> int:
        clock["t"] += 7_000_000
        return clock["t"]
    return clock, wall


def write_history_demo(folder: str) -> None:
    """A history of the Modbus gateway in <data>/history/ before the node starts: a master
    polls two units over a few minutes (one of them once answers with an exception), an
    operator looks at the line from the web console; the node goes on writing it."""
    from ser2netweb.engine.modbus import rtu_wrap
    from ser2netweb.history.store import HistoryStore

    clock, wall = _clocked(25 * 60)
    st = HistoryStore(os.path.join(folder, "history", f"m-{HISTORY_GW}"), f"m-{HISTORY_GW}",
                      limit=100 * MB, label="Modbus-GW", kind="mapping",
                      wall_ns=wall, ref_ns=wall)
    st.event("port-open", port="/dev/ttyUSB2", baudrate=9600, parity="E")
    master = st.open_session("modbus-tcp", "10.20.0.31:50122", "", "", may_write=True)
    for i in range(24):
        unit = 1 if i % 3 else 2
        tid = 100 + i
        st.to_device(master, rtu_wrap(unit, bytes([4, 0, 0, 0, 2])))
        if unit == 2 and i == 9:
            st.from_device(rtu_wrap(unit, bytes([0x84, 0x02])), master, unit=unit, tid=tid)
        else:
            value = 2150 + i * 3
            st.from_device(rtu_wrap(unit, bytes([4, 4, 0x41, 0xAC, value >> 8, value & 0xFF])),
                           master, unit=unit, tid=tid)
        clock["t"] += 30 * 10**9
    st.to_device(master, rtu_wrap(1, bytes([6, 0, 10, 0, 1])))
    st.from_device(rtu_wrap(1, bytes([6, 0, 10, 0, 1])), master, unit=1, tid=200)
    viewer = st.open_session("web", "10.20.0.8:61002", "operator1", "operator")
    st.close_session(viewer, "closed", bytes_in=0, bytes_out=0)
    st.close()


def write_line_history(folder: str, mid: str, label: str, port: str, *, hours: float,
                       kind: str, peer: str, user: str, ask: bytes, answer: bytes,
                       count: int) -> None:
    """A plainer history for the History overview (another size and coverage): a client
    asks the device `count` times over `hours`, the device answers each time."""
    from ser2netweb.history.store import HistoryStore

    clock, wall = _clocked(hours * 3600)
    st = HistoryStore(os.path.join(folder, "history", f"m-{mid}"), f"m-{mid}",
                      limit=100 * MB, label=label, kind="mapping", wall_ns=wall, ref_ns=wall)
    st.event("port-open", port=port)
    sid = st.open_session(kind, peer, user, "operator" if user else "", may_write=True)
    step = int(hours * 3600 * 10**9 / count)
    for i in range(count):
        st.to_device(sid, ask)
        st.from_device(answer.replace(b"#", str(1000 + i % 97).encode()), sid)
        clock["t"] += step
    st.close_session(sid, "closed", bytes_in=len(ask) * count, bytes_out=len(answer) * count)
    st.close()


def prepare_a(folder: str, can: bool, history: bool) -> None:
    """The files the first node reads at start: the CAN database, the lines' histories."""
    if can:
        write_can_db(folder)
    if history:
        write_history_demo(folder)
        write_line_history(folder, PLC_1, "PLC-1", "COM3", hours=54, kind="rfc2217",
                           peer="10.20.0.14:49731", user="", ask=b"RD D100\r",
                           answer=b"D100=#\r", count=1600)
        write_line_history(folder, SCALE_2, "Scale-2", "/dev/ttyUSB0", hours=7, kind="raw",
                           peer="10.20.0.22:53310", user="", ask=b"W\r\n",
                           answer=b"ST,GS,+00#.5 kg\r\n", count=900)


def prepare_b(folder: str, history: bool) -> None:
    """The second node's: a history of its robot arm."""
    if history:
        write_line_history(folder, ROBOT_ARM, "Robot-arm", "/dev/ttyACM0", hours=30,
                           kind="telnet", peer="10.20.0.40:40112", user="", ask=b"POS?\r\n",
                           answer=b"POS 12.0 #.0 88.5 0.0\r\n", count=2400)


# the archive destinations (Settings -> Traffic history -> Archive destinations): a folder
# of this computer (a temporary one under /var/tmp, uploaded to at once) and an SFTP server
# with a made-up host and host key (daily: nothing is sent while the shot is taken)
ARCHIVE_FOLDER_ID, ARCHIVE_SFTP_ID = "a7c41e0d9b2f3a10", "b2d9f07c41e5a3b8"


def demo_archive(folder: str) -> dict:
    import base64
    import hashlib
    blob = (b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + hashlib.sha256(b"demo host key").digest())
    return {"destinations": [
        {"id": ARCHIVE_FOLDER_ID, "name": "nas-archive", "protocol": "folder", "folder": folder,
         "format": "text", "can_format": "candump", "gzip": True, "schedule": "hourly"},
        {"id": ARCHIVE_SFTP_ID, "name": "offsite-sftp", "protocol": "sftp",
         "host": "sftp.example.net", "username": "archive", "folder": "/srv/archive/gateway-a",
         "host_key": "ssh-ed25519 " + base64.b64encode(blob).decode(),
         "credentials": {"password": "demo-archive-pass"},
         "format": "pcapng", "can_format": "blf", "gzip": True, "schedule": "daily",
         "lines": [f"m-{HISTORY_GW}", f"m-{PLC_1}"]}]}


# the simulated board: its environment (made-up identity) and the console's library
BOARD_ENV = {"bootdelay": "2", "baudrate": "115200", "board": "demo-som",
             "serial#": "DEMO-0057", "ethaddr": "02:00:00:10:00:57", "loadaddr": "0x40200000",
             "ipaddr": "192.0.2.57", "serverip": "192.0.2.1", "netmask": "255.255.255.0",
             "bootcmd": "run distro_bootcmd", "stdin": "serial", "stdout": "serial",
             "stderr": "serial"}


def demo_bootenv() -> dict:
    """Two profiles, Board-07's default environment and (3.8.0) its bootloader settings: a
    two-step webhook reset of a made-up PDU (its URLs are secrets: never shown)."""
    return {"profiles": {
        "lab-net": {"type": "uboot", "description": "Bench network: a static address, the "
                                                    "kernel over TFTP",
                    "vars": {"ipaddr": "{ip}", "serverip": "10.99.0.1",
                             "netmask": "255.255.255.0", "bootfile": "zImage",
                             "netboot": "tftpboot ${loadaddr} ${bootfile}; bootz ${loadaddr}",
                             "bootcmd": "run netboot"},
                    "params": [{"name": "ip", "kind": "ipv4", "label": "IP address"}]},
        "storage-boot": {"type": "uboot", "description": "Back to booting from storage",
                         "vars": {"bootdelay": "3", "bootcmd": "run distro_bootcmd",
                                  "netboot": "", "bootfile": ""}}},
        "mappings": {BOARD: {"profile": "lab-net", "values": {"ip": "10.99.0.57"},
                             "mode": "merge", "expect": {"serial#": "DEMO-0057"}}},
        "boards": {BOARD: {"type": "uboot", "options": {
            "prompt": "=> ", "reset": {"method": "webhook", "webhook_mode": "two_step",
                                       "off_body": '{"state": "off"}', "on_body": '{"state": "on"}',
                                       "off_s": 5, "settle_s": 1}},
            "credentials": {"webhook_off_url": "https://pdu-bench.example.net/outlet/7/off",
                            "webhook_on_url": "https://pdu-bench.example.net/outlet/7/on",
                            "webhook_header": "Authorization: Bearer demo-token"}}}}


def _item(n: int, kind: str, name: str, **rest) -> dict:
    return {"id": f"c0de{n:012x}", "kind": kind, "name": name, **rest}


def demo_library() -> dict:
    """The console's commands: shared ones, Board-07's own, the admin's own."""
    return {
        "shared": [_item(1, "command", "Ctrl-C", key="ctrl-c",
                         description="Interrupt what runs on the device"),
                   _item(2, "command", "help", text="help", eol="cr")],
        "mappings": {BOARD: [
            _item(3, "command", "U-Boot version", text="version", eol="cr"),
            _item(4, "command", "Show the address", text="printenv ipaddr", eol="cr"),
            _item(5, "sequence", "Set network address", eol="cr", timeout_s=5,
                  description="Sets ipaddr and serverip and reads ipaddr back",
                  errors=[{"text": "Unknown command"}],
                  params=[{"name": "ip", "label": "IP address", "kind": "ipv4",
                           "default": "10.99.0.57"}],
                  steps=[{"type": "send", "text": "setenv ipaddr {ip}"},
                         {"type": "wait", "text": "=> "},
                         {"type": "send", "text": "setenv serverip 10.99.0.1"},
                         {"type": "wait", "text": "=> "},
                         {"type": "send", "text": "printenv ipaddr"},
                         {"type": "verify", "text": "ipaddr={ip}"}]),
            _item(6, "sequence", "Stop autoboot", eol="cr",
                  steps=[{"type": "wait", "text": "Hit any key to stop autoboot",
                          "timeout_s": 30},
                         {"type": "send", "key": "space"},
                         {"type": "wait", "text": "=> "}])]},
        "users": {"admin": [_item(7, "command", "Reset the board", text="reset", eol="cr")]}}


def start_board(tmp: str):
    """The U-Boot simulator of the tests (tests/_uboot_sim.py) on a PTY, in a thread with
    its own event loop, stopped at its prompt; the mapping opens the PTY through the link
    ttyBOARD0 in the nodes' folder. (stop, "ttyBOARD0")."""
    import asyncio
    import importlib
    uboot_sim = importlib.import_module("tests._uboot_sim")
    PtySim, UBootSim = uboot_sim.PtySim, uboot_sim.UBootSim

    loop = asyncio.new_event_loop()
    ready = threading.Event()
    held: dict = {}

    def run() -> None:
        asyncio.set_event_loop(loop)
        sim = UBootSim(env=dict(BOARD_ENV))
        held["pty"] = loop.run_until_complete(PtySim(sim).start(boot=True))
        loop.call_later(0.3, sim.feed, b" ")   # (a key stops the autoboot)
        ready.set()
        loop.run_forever()
    threading.Thread(target=run, daemon=True).start()
    ready.wait(10)
    os.symlink(held["pty"].path, os.path.join(tmp, "ttyBOARD0"))

    def stop() -> None:
        loop.call_soon_threadsafe(loop.stop)
    return stop, "ttyBOARD0"


def write_can_db(folder: str) -> None:
    """The demo database in the first bus's folder (<data>/can/<id>/db/) before the node
    starts: the config attaches it, so it is read at start."""
    path = os.path.join(folder, "can", CAN_A, "db")
    os.makedirs(path)
    with open(os.path.join(path, CAN_DB), "w", encoding="utf-8") as fh:
        fh.write(DEMO_DBC)


DEMO_MAPPINGS_B = [
    {"id": ROBOT_ARM, "name": "Robot-arm", "enabled": False,
     "serial": {"port": "/dev/ttyACM0", "baudrate": 115200},
     "network": {"mode": "server", "protocol": "raw", "bind_ip": "0.0.0.0", "port": 4001}},
    {"name": "Welder-3", "enabled": False, "serial": {"port": "COM4", "baudrate": 9600},
     "network": {"mode": "server", "protocol": "rfc2217", "bind_ip": "0.0.0.0", "port": 4002}},
    {"name": "Weigh-east", "enabled": False, "serial": {"port": "/dev/ttyUSB3", "baudrate": 19200},
     "network": {"mode": "server", "protocol": "raw", "bind_ip": "0.0.0.0", "port": 4003}},
]


def wait_port(port: int, timeout: float = 30) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def start_node(tmp: str, name: str, cfg: dict, version: str,
               prepare: Callable[[str], None] | None = None):
    folder = os.path.join(tmp, name)
    os.makedirs(folder)
    if prepare is not None:   # (files the node reads at start)
        prepare(folder)
    path = os.path.join(folder, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)
    # --as-version: the version is set before ser2netweb.py imports ser2netweb (every module takes it
    # from there)
    code = ("import runpy, sys, ser2netweb\n"
            f"if {version!r}: ser2netweb.__version__ = {version!r}\n"
            "sys.argv = ['ser2netweb.py'] + sys.argv[1:]\n"
            "runpy.run_path('ser2netweb.py', run_name='__main__')\n")
    log = open(os.path.join(folder, "out.log"), "wb")
    # run in the temporary folder, where the demo GPS device is (a short relative path on
    # the pages instead of this machine's folders); ser2netweb.py by its full path
    code = code.replace("'ser2netweb.py', run_name", repr(os.path.join(ROOT, "ser2netweb.py")) + ", run_name")
    return subprocess.Popen([sys.executable, "-c", code, "--no-bootstrap", "--config", path],
                            cwd=tmp, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                            env=dict(os.environ, PYTHONPATH=ROOT))


def start_gps(tmp: str):
    """A PTY pair (socat) and a thread that writes NMEA sentences into one end; the mapping
    opens the other. (None, None) without socat."""
    socat = shutil.which("socat")
    if not socat:
        print("warning: no socat on PATH: the console screenshot is skipped")
        return None, None, ""
    dev, feed = os.path.join(tmp, "ttyGPS0"), os.path.join(tmp, "gps-feed")
    proc = subprocess.Popen([socat, f"pty,raw,echo=0,link={dev}", f"pty,raw,echo=0,link={feed}"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    for _ in range(50):
        if os.path.exists(dev) and os.path.exists(feed):
            break
        time.sleep(0.1)
    stop = threading.Event()

    def feed_loop():
        try:
            with open(feed, "wb", buffering=0) as fh:
                while not stop.is_set():
                    for line in NMEA:
                        fh.write(line)
                    stop.wait(0.5)
        except OSError:  # (socat ended)
            pass
    threading.Thread(target=feed_loop, daemon=True).start()
    return proc, stop, "ttyGPS0"  # (relative to the nodes' folder: start_node)


def capture(page, base: str, lang: str, out: str, cluster_port: int, console: bool,
            pages: list[str], tokens: dict[str, str]) -> None:
    os.makedirs(out, exist_ok=True)

    def shot(name: str, element: str | None = None, hide: str = "", css: str = "") -> None:
        """`hide`: a CSS selector of what to leave out of this shot; `css`: more style for
        it (both only meanwhile)."""
        path = os.path.join(out, name)
        if hide:
            css += f" {hide} {{ display: none !important; }}"
        style = page.add_style_tag(content=css) if css else None
        if element:
            page.locator(element).first.screenshot(path=path)
        else:
            page.screenshot(path=path)
        if style is not None:
            style.evaluate("e => e.remove()")
        print(f"  {os.path.relpath(path, ROOT)}")

    page.goto(f"{base}/lang/{lang}?next=/login")
    page.wait_for_selector("input[name=username]")
    if "main" in pages:
        shot("01-login.png")
    page.fill("input[name=username]", "admin")
    page.fill("input[name=password]", PASSWORD)
    page.click("form[action$='/login'] button[type=submit]")
    page.wait_for_url(f"{base}/")
    if "main" in pages:
        capture_main(page, base, shot, cluster_port, console)
    if "can" in pages:
        capture_can(page, base, shot)
    if "history" in pages:
        capture_history(page, base, shot)
    if "bootenv" in pages:
        capture_bootenv(page, base, shot)
    if "console" in pages:
        capture_console(page, base, shot)
    if "changes" in pages:
        capture_changes(page, base, shot)
    if "lab" in pages:
        capture_lab(page, base, shot, tokens)
    page.click("form[action$='/logout'] button")
    page.wait_for_url(f"{base}/login")


def capture_main(page, base: str, shot, cluster_port: int, console: bool) -> None:
    """The dashboard, the cluster panel, the console, a mapping's form, Settings, Fleet updates."""
    page.wait_for_selector("table.grid")
    try:
        page.wait_for_function(
            "p => document.querySelector('#cluster') && "
            "document.querySelector('#cluster').textContent.includes(':' + p)",
            arg=str(cluster_port), timeout=20000)
    except Exception:
        print("warning: the second node did not appear in the cluster panel")
    page.wait_for_timeout(800)
    # (without the one-time notice an upgrade to 3.6 shows admins)
    shot("02-dashboard.png", hide="#history-notice")
    if page.query_selector("#cluster"):
        shot("06-cluster.png", "#cluster")
    if console:
        page.locator("tr", has_text="GPS-roof").locator("button[hx-get$='/console-view']").click()
        page.wait_for_selector("#term .xterm")
        page.click("#form-panel [data-term-mode]")   # hex view
        page.wait_for_timeout(2500)
        shot("05-console.png", "#form-panel")
        page.click("#console-close")
        page.wait_for_timeout(300)
    page.click("button[hx-get$='/api/mappings/form']")
    # (3.10.0: the advanced settings are folded sections, MQTT among them)
    page.wait_for_selector("#form-panel input[name=mqtt_base_topic]", state="attached")
    page.fill("#form-panel input[name=name]", "PLC-2")
    page.wait_for_timeout(400)
    # (its buttons stay at the bottom of the window while the form is longer than it: at
    # the end of the form in the shot)
    shot("03-add-mapping.png", "#form-panel", css="#form-panel .form-bar { position: static !important; }")
    # the Notifications panel: the top of Settings shows this machine's paths and host name
    page.goto(f"{base}/settings")
    page.wait_for_load_state("networkidle")
    shot("04-settings.png", "#notifications")
    # the Fleet updates page: this node and the cluster's second node
    page.goto(f"{base}/fleet")
    page.wait_for_load_state("networkidle")
    try:
        page.wait_for_function(
            "() => document.querySelectorAll('#fleet table tbody tr').length >= 2", timeout=20000)
    except Exception:
        print("warning: the second node did not appear on the Fleet updates page")
    page.wait_for_timeout(800)
    shot("07-fleet.png", "#fleet")


def capture_history(page, base: str, shot) -> None:
    """The Modbus gateway's History tab (its events, the Modbus fields decoded), Settings →
    Traffic history, its archive destinations (the folder's first upload done) and the
    History overview (every line of both nodes)."""
    page.goto(f"{base}/")
    page.wait_for_selector("table.grid")
    page.click(f"#m-{HISTORY_GW}-history")
    page.wait_for_selector("#form-panel [data-h-sessions] tr.history-session")
    page.click("#form-panel [data-h-tab=events]")
    page.wait_for_selector("#form-panel [data-h-events] .h-modbus")
    page.wait_for_timeout(500)
    # (the list opens at its newest event: the shot starts at its first, under its header)
    page.evaluate("document.querySelectorAll('#form-panel .history-scroll')"
                  ".forEach(e => { e.scrollTop = 0; })")
    shot("08-history.png", "#form-panel",
         css="#form-panel .history-scroll { max-height: 520px; }")
    page.goto(f"{base}/settings")
    page.wait_for_load_state("networkidle")
    # (without the note that the sizes don't fit this machine's disk: how full the disk of the
    # machine that takes the shots is, is no part of it)
    shot("09-settings-history.png", "#traffic-history", hide="#traffic-history > .banner.warn")
    # the archive destinations: the folder uploads now (the SFTP server waits for its
    # schedule: no connection is made)
    page.goto(f"{base}/settings/archive")
    row = f"tr[data-archive-row='{ARCHIVE_FOLDER_ID}']"
    if not page.query_selector(f"{row} .tag-ok"):
        page.locator(row).locator("form[action$='/upload'] button").click()
        page.wait_for_load_state("networkidle")
        for _ in range(30):
            page.goto(f"{base}/settings/archive")
            if page.query_selector(f"{row} .tag-ok"):
                break
            page.wait_for_timeout(1000)
        else:
            print("warning: the folder destination did not upload")
    page.wait_for_timeout(300)
    shot("11-archive.png", "#archive-destinations")
    # the History overview: the chains of the lines with traffic checked first
    for key in (HISTORY_GW, PLC_1, SCALE_2):
        ui_call(page, "GET", f"/api/history/m-{key}/verify")
    page.goto(f"{base}/history")
    try:
        page.wait_for_function(
            "() => document.querySelectorAll('[data-ho-lines] tr:not(.empty)').length >= 9 && "
            "document.querySelector('[data-ho-lines]').textContent.includes('gateway-b')",
            timeout=30000)
    except Exception:
        print("warning: the second node's lines did not appear in the History overview")
    page.wait_for_timeout(800)
    shot("10-history-overview.png", "#history-overview")


def setup_bootenv(page) -> None:
    """Once, before the shots: read Board-07's environment, then apply the profile lab-net
    to it (a backup and the environment after it: three snapshots and two jobs)."""
    status = ui_call(page, "POST", f"/api/mappings/{BOARD}/bootenv/pull?wait=60")
    print(f"  bootloader: read {status}")
    status = ui_call(page, "POST", f"/api/mappings/{BOARD}/bootenv/apply?wait=60",
                     {"profile": "lab-net", "values": {"ip": "10.99.0.57"}})
    print(f"  bootloader: apply {status}")


def capture_bootenv(page, base: str, shot) -> None:
    """The bootloader environment (Preview): Board-07's console with its bootloader pane
    (the row's Bootloader button), the board's snapshots with the environment after the
    apply compared with the first read; the Bootloader part of Board-07's form; Settings →
    Bootloader profiles (the profiles and the reset queue)."""
    page.goto(f"{base}/")
    page.wait_for_selector("table.grid")
    page.add_style_tag(content=".term { height: 200px !important; }")
    page.click(f"#m-{BOARD}-more")   # (3.10.0: Bootloader and Edit are in the row's More menu)
    page.click(f"#m-{BOARD}-bootloader")
    page.wait_for_selector("#term .xterm")
    pane = page.locator("#bootenv-pane")
    pane.locator("[data-be-act=snapshots]").wait_for()
    pane.locator("[data-be-act=snapshots]").click()
    form = pane.locator(".be-compare")
    form.wait_for()
    # (newest first: the environment after the apply, its backup, the read)
    picks = form.locator("select")
    picks.nth(1).select_option("this")
    picks.nth(2).select_option(index=picks.nth(2).locator("option").count() - 1)
    form.locator("[data-be-act=compare]").click()
    pane.locator("table.be-diff").wait_for()
    page.wait_for_timeout(500)
    shot("12-bootloader.png", "#bootenv-pane")
    page.click("#console-close")
    page.wait_for_timeout(300)
    # the board's form: its Bootloader part (the default environment, the connection, the
    # two-step webhook reset; the folded groups stay folded)
    page.click(f"#m-{BOARD}-more")
    page.click(f"#m-{BOARD}-edit")
    page.wait_for_selector("#bootloader-form [data-be-path='board.credentials.webhook_on_url']")
    page.wait_for_timeout(300)
    shot("12-bootloader-form.png", "#bootloader-form",
         css="#form-panel .form-bar { position: static !important; }")   # (not over the part)
    page.click("#form-cancel")
    page.wait_for_timeout(300)
    page.goto(f"{base}/settings#bootloader-profiles")
    page.wait_for_selector("[data-be=profiles] table")
    page.wait_for_selector("[data-be=settings] input")
    page.wait_for_timeout(300)
    shot("12-bootloader-profiles.png", "#bootloader-profiles")


def capture_console(page, base: str, shot) -> None:
    """Board-07's console with its Commands panel: a saved command sent, the sequence "Set
    network address" run (its steps shown in the jobs)."""
    page.goto(f"{base}/")
    page.wait_for_selector("table.grid")
    # a taller terminal (set before it opens: it fits itself then), the panel in full with
    # its jobs (it scrolls beside a terminal of the usual height)
    page.add_style_tag(content=".term { height: 600px !important; } "
                               ".console-cmds { max-height: none !important; }")
    page.locator("tr", has_text="Board-07").locator("button[hx-get$='/console-view']").click()
    page.wait_for_selector("#term .xterm")
    panel = page.locator("#console-cmds")
    panel.locator(".cmd-item button", has_text="Set network address").wait_for()
    panel.locator(".cmd-item button", has_text="U-Boot version").click()
    page.wait_for_timeout(1200)
    panel.locator(".cmd-item button", has_text="Set network address").click()
    page.locator("#cmds-pane button.primary").click()
    page.wait_for_function("() => { const j = document.querySelector('#console-cmds "
                           ".cmd-job .state'); return j && !/running|queued/.test(j.className) "
                           "&& document.querySelector('#console-cmds .cmd-job-detail li'); }",
                           timeout=30000)
    page.wait_for_timeout(1500)
    shot("13-console-commands.png", "#form-panel")
    page.click("#console-close")
    page.wait_for_timeout(300)


def signed_in(browser, base: str, user: str):
    """A browser context signed in as `user` (English), and its page on the dashboard."""
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    page = ctx.new_page()
    page.goto(f"{base}/lang/en?next=/login")
    page.fill("input[name=username]", user)
    page.fill("input[name=password]", PASSWORD)
    page.click("form[action$='/login'] button[type=submit]")
    page.wait_for_url(f"{base}/")
    page.wait_for_selector("table.grid")
    return ctx, page


def setup_changes(browser, base: str) -> None:
    """Once, before the shots: versions of config.json by two accounts — operator1 changes
    Scale-2's baud rate, then admin PLC-1's listen port and baud rate, each with "Apply and
    save as default" in the mapping's form."""
    for user, name, baud, port in (("operator1", "Scale-2", "38400", None),
                                   ("admin", "PLC-1", "19200", "4011")):
        ctx, page = signed_in(browser, base, user)
        row = page.locator("tr", has_text=name)
        row.locator("[data-menu-toggle]").click()   # (3.10.0: Edit is in the row's More menu)
        row.locator("button[hx-get$='/form']").first.click()
        form = page.locator("#form-panel form")
        form.locator("select[name=serial_baudrate]").wait_for()
        form.locator("select[name=serial_baudrate]").select_option(baud)
        if port:
            form.locator("input[name=network_port]").fill(port)
        form.locator("button[name=save_default]").click()
        page.wait_for_function("() => !document.querySelector('#form-panel form')",
                               timeout=15000)
        page.wait_for_timeout(1500)   # (a version a second: its name is its time)
        ctx.close()
        print(f"  change history: {user} changed {name}")
    # (3.9.0) the admin changes Board-07's bootloader prompt — a version in which only a
    # mapping's bootloader changed — and keeps the oldest version with a note
    ctx, page = signed_in(browser, base, "admin")
    status = page.evaluate(
        """async path => {
          const token = document.querySelector('meta[name="csrf-token"]').content;
          const headers = {"Content-Type": "application/json", "Accept": "application/json",
                           "X-CSRF-Token": token};
          const now = await (await fetch(path, {headers})).json();
          const options = Object.assign({}, now.board.options, {prompt: "U-Boot> "});
          const r = await fetch(path, {method: "PUT", headers,
            body: JSON.stringify({type: now.board.type, options, custom: now.board.custom,
                                  rev: now.rev})});
          return r.status;
        }""", f"/api/mappings/{BOARD}/bootloader")
    assert status == 200, f"Board-07's bootloader: {status}"
    page.wait_for_timeout(1500)
    page.goto(f"{base}/changes")
    oldest = page.locator("#changes-versions tbody tr").last
    oldest.locator("details.version-keep summary").click()
    oldest.locator("details.version-keep input[name=note]").fill("Before the line test")
    oldest.locator("details.version-keep button[type=submit]").click()
    page.wait_for_selector("#changes-versions")
    ctx.close()
    print("  change history: admin changed Board-07's bootloader, kept the oldest version")


def capture_changes(page, base: str, shot) -> None:
    """Settings → Change history: the versions with their authors, the newest one's
    differences from the one before it."""
    page.goto(f"{base}/changes")
    page.wait_for_selector("#changes-versions")
    page.locator("#changes-versions tbody tr").nth(2).locator(
        "a[href*='#changes-diff']").first.click()
    page.wait_for_selector("#changes-diff")
    page.wait_for_timeout(500)
    shot("14-change-history.png", "#change-history")


def setup_lab(page, base: str) -> dict[str, str]:
    """Three assistant tokens made in the form, by the admin: {name: the token}."""
    made = {}
    for name, preset, lines in (("claude-bench", 1, ["Board-07"]),
                                ("night-tests", 2, ["Board-07", "GPS-roof", "Modbus-GW"]),
                                ("log-reader", 0, [])):
        page.goto(f"{base}/settings/assistant-tokens/new")
        lab_form(page, name, preset, lines)
        page.locator("[data-assistant-token] button[type=submit]").click()
        made[name] = page.locator("#assistant-tokens .token-box").first.inner_text().strip()
    return made


def lab_form(page, name: str, preset: int, lines: list[str]) -> None:
    page.fill("[data-assistant-token] input[name=name]", name)
    for line in lines:
        page.locator("[data-line-choice]", has_text=line).locator("input").check()
    if not lines:
        page.check("input[name=all_lines]")
    page.locator("[data-presets] button").nth(preset).click()


def mcp_tool(base: str, token: str, name: str, **args) -> str:
    """A tool call as an assistant makes it: the answer's texts."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": args}}
    req = urllib.request.Request(  # noqa: S310  (this script's own node)
        f"{base}/mcp", json.dumps(body).encode(), {
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25"})
    with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310
        return "\n".join(c["text"] for c in json.load(r)["result"]["content"])


def capture_lab(page, base: str, shot, tokens: dict[str, str]) -> None:
    """An assistant token's form and the list; then an assistant works on Board-07 and asks for its
    reset: the Assistants page, the board's console and its row meanwhile. The answer is No (a
    PTY has no reset line)."""
    page.goto(f"{base}/settings/assistant-tokens/new")
    lab_form(page, "claude-bench", 1, ["Board-07"])
    page.evaluate("document.activeElement.blur()")
    shot("15-assistant-token-form.png", "section.panel")
    page.goto(f"{base}/settings")
    shot("16-assistant-tokens.png", "#assistant-tokens")
    bench = tokens["claude-bench"]
    print("   ", mcp_tool(base, bench, "reserve_line", line="Board-07", minutes=30,
                          reason="Why the board starts the old system")[:120])
    for text in ("version", "printenv bootcmd"):
        print("   ", mcp_tool(base, bench, "send_and_read", line="Board-07", text=text,
                              wait_for="=> ")[:120])
    said: list[str] = []
    ask = threading.Thread(target=lambda: said.append(mcp_tool(
        base, bench, "set_lines", line="Board-07", action="Reset", reply_when="Hit any key",
        reply=" ", wait_for="=> ", timeout_s=20)), daemon=True)
    ask.start()
    page.goto(f"{base}/assistants")
    # (its buttons take a click once the request has stood there for a second)
    page.wait_for_selector(".ai-request button[aria-disabled='false']")
    page.wait_for_timeout(300)
    shot("17-assistants.png", "main")
    page.goto(f"{base}/")
    row = page.locator("tr", has_text="Board-07")
    row.locator(".tag-ai").wait_for()
    shot("18-assistant-mark.png", "section.panel:has(table.grid)")
    page.add_style_tag(content=".term { height: 300px !important; }")
    row.locator("button[hx-get$='/console-view']").click()
    page.wait_for_selector("#term .xterm")
    page.wait_for_selector(".ai-bar-row")
    page.wait_for_timeout(1500)
    shot("19-console-assistant.png", "#form-panel")
    page.click("#console-close")
    page.goto(f"{base}/assistants")
    page.locator(".ai-request button[id$='-no'][aria-disabled='false']").click()
    ask.join(60)
    # for the next language: the token may ask again, and the answered request has gone
    page.locator("button[id^='ai-q-']").click()
    page.wait_for_selector(".ai-request", state="detached", timeout=90_000)
    print("   ", (said or ["no answer"])[0][:160])
    mcp_tool(base, bench, "release_line", line="Board-07")


def ui_call(page, method: str, path: str, body: dict | None = None) -> int:
    """A call of the web UI's JSON API as the signed-in user (the page's CSRF token, the
    session cookie); its HTTP status."""
    return page.evaluate(
        """async ([method, path, body]) => {
          const token = document.querySelector('meta[name="csrf-token"]').content;
          const r = await fetch(path, {method, body: body === null ? undefined : JSON.stringify(body),
            headers: {"Content-Type": "application/json", "Accept": "application/json",
                      "X-CSRF-Token": token}});
          return r.status;
        }""", [method, path, body])


# moves the simulated speed (the drive mode with it) and warms the cabin for about 30 s, a
# value every 200 ms, in the page (not awaited): the Signals tab then plots curves
SIGNALS_RUN = """path => {
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const put = values => fetch(path, {method: "PUT", body: JSON.stringify({values}),
    headers: {"Content-Type": "application/json", "Accept": "application/json",
              "X-CSRF-Token": token}});
  let i = 0;
  const step = () => {
    const v = 52 + 20 * Math.sin(i / 9) + 5 * Math.sin(i / 2.3);
    put([{message: "VehicleStatus", signal: "Speed", value: Math.round(v * 100) / 100},
         {message: "VehicleStatus", signal: "Mode", value: v > 66 ? "Sport" : "Drive"},
         {message: "Climate", signal: "CabinTemp", value: 18.5 + Math.min(i, 60) / 15}]);
    if (++i < 150) setTimeout(step, 200);
  };
  step();
}"""


def capture_can(page, base: str, shot) -> None:
    """The CAN pages (see the module's text)."""
    bus = f"{base}/can/{CAN_A}"
    # the list: vehicle-bench and peer-node running, hil-rig stopped. vehicle-bench starts
    # again first, so each language's shots begin alike (its counters, the signals' plots)
    page.goto(f"{base}/can")
    running = "#can-buses tr[data-bid='{0}'][data-state='running']"
    page.wait_for_selector(running.format(CAN_A))
    page.wait_for_selector(running.format(CAN_B))
    assert ui_call(page, "POST", f"/api/can/buses/{CAN_A}/restart") == 200, \
        "vehicle-bench did not start again"
    page.wait_for_timeout(500)
    page.wait_for_selector(running.format(CAN_A))
    page.wait_for_timeout(3000)   # (a poll with the rates of a few seconds)
    shot("can-01-buses.png", "section[data-can-page=list]")
    # a bus: the header and the Trace tab
    page.goto(bus)
    page.wait_for_selector("[data-trace-scroll] .trace-row")
    page.evaluate(SIGNALS_RUN, f"/api/can/buses/{CAN_A}/restbus/values")
    page.wait_for_timeout(3000)
    shot("can-02-trace.png", "section.can-bus")
    # the other tabs: the bus's title and the tabs above each (not the header)
    only_tab = "#can-header, #connect"
    page.click("#tab-ids")
    page.wait_for_selector("[data-ids-body] tr:not(.empty)")
    page.wait_for_timeout(2500)
    shot("can-03-identifiers.png", "section.can-bus", hide=only_tab)
    page.click("#tab-signals")
    speed = page.locator("[data-sig-body] tr", has_text="Speed")
    speed.wait_for(timeout=90000)   # (once the simulated node's frame was decoded)
    speed.locator("input[type=checkbox]").check()
    page.locator("[data-sig-body] tr", has_text="CabinTemp").locator(
        "input[type=checkbox]").check()
    page.wait_for_timeout(6000)
    shot("can-04-signals.png", "section.can-bus", hide=only_tab)
    page.click("#tab-bittiming")
    page.click("#bt-go")
    page.wait_for_selector("[data-bt-result]:not([hidden]) [data-bt-rows] tr")
    page.wait_for_timeout(500)
    # the calculator and its result, the long tables as scroll boxes of a few rows; not
    # the register reader and the bit-rate scan below them
    shot("can-06-bit-timing.png", "section.can-bus",
         hide=f"{only_tab}, #panel-bittiming [data-bt-regs], #panel-bittiming [data-bt-scan]",
         css="#panel-bittiming .table-scroll { max-height: 250px; overflow: hidden; }")
    # hil-rig, alone on its simulated bus: nobody acknowledges its frames (for a while)
    page.goto(f"{base}/can")
    assert ui_call(page, "POST", f"/api/can/buses/{CAN_C}/start") == 200, "hil-rig did not start"
    try:
        page.goto(f"{base}/can/{CAN_C}#diagnosis")
        page.wait_for_selector("[data-diag-list] .diag-error", timeout=20000)
        page.wait_for_timeout(3500)   # (the header's next poll names the finding too)
        shot("can-05-diagnosis.png", "section.can-bus")
    finally:
        ui_call(page, "POST", f"/api/can/buses/{CAN_C}/stop")
    # the form: its essentials (the adapter, the bit timing, listening or taking part), the
    # advanced bit timing open with TDC (tdco as the Bit timing tab suggests it for
    # 2 Mbit/s); the folded sections and their index left out (the essentials as wide as
    # the form), the buttons under the essentials
    page.goto(f"{bus}/edit")
    form = page.locator("#can-form")
    form.wait_for()
    advanced = form.locator("details", has=page.locator("select[name='bus.tdc_mode']"))
    if advanced.get_attribute("open") is None:
        advanced.locator("summary").click()
    form.locator("select[name='bus.tdc_mode']").select_option("auto")
    form.locator("input[name='bus.tdco']").fill("30")
    form.locator("input[name='bus.tdco']").blur()
    page.wait_for_timeout(300)
    shot("can-07-bus-form.png", "section.can-form-page",
         hide="#can-form details.fsec, #can-form .form-index",
         css="#can-form .form-bar { position: static !important; }"
             " #can-form .form-layout { display: block !important; }")


PAGES = {"main": "the sign-in, dashboard, cluster, console, mapping form, Settings and "
                 "Fleet updates shots",
         "can": "the CAN pages",
         "history": "a History tab, Settings → Traffic history, its archive destinations and "
                    "the History overview",
         "bootenv": "a console's bootloader pane, a mapping form's Bootloader part and "
                    "Settings → Bootloader profiles (a simulated U-Boot board read and "
                    "written first)",
         "console": "a console's Commands panel (the simulated board)",
         "changes": "the change history (versions written by two accounts first)",
         "lab": "assistant tokens, the Assistants page, an assistant's marks (the simulated board)"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--lang", nargs="+", default=["en", "tr"], choices=["en", "tr"])
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "screenshots"))
    ap.add_argument("--pages", nargs="+", default=list(PAGES), choices=list(PAGES),
                    help="; ".join(f"{k}: {v}" for k, v in PAGES.items()))
    ap.add_argument("--as-version", default="", help="the version the UI shows")
    args = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="ser2net_shots_")
    ui_a, ui_b, mapping_port, board_port = free_port(), free_port(), free_port(), free_port()
    cluster = {"enabled": True, "key": CLUSTER_KEY,
               "discovery_port": free_port(socket.SOCK_DGRAM)}
    can = "can" in args.pages
    history = "history" in args.pages
    # the archive's folder destination: a folder of its own that reads like one
    archive = tempfile.mkdtemp(prefix="nas-archive-", dir="/var/tmp") if history else ""
    socat, stop, gps = start_gps(tmp) if "main" in args.pages else (None, None, "")
    stop_board, board = (start_board(tmp) if {"main", "bootenv", "console", "lab"} & set(args.pages)
                         else (None, ""))
    nodes = []
    try:
        nodes.append(start_node(tmp, "a", {
            "admin_ui": {"bind_ip": "0.0.0.0", "port": ui_a, "node_name": "gateway-a",
                         "mcp": "lab" in args.pages},
            "users": users(),
            "cluster": cluster, "mappings": demo_mappings(gps, mapping_port, board, board_port),
            "can_buses": demo_can_buses() if can else [],
            "console_library": demo_library(), "bootenv": demo_bootenv(),
            **({"history": {"archive": demo_archive(archive)}} if archive else {})},
            args.as_version, prepare=lambda folder: prepare_a(folder, can, history)))
        nodes.append(start_node(tmp, "b", {
            "admin_ui": {"bind_ip": "0.0.0.0", "port": ui_b, "node_name": "gateway-b"},
            "users": users()[:1],
            "cluster": cluster, "mappings": DEMO_MAPPINGS_B}, args.as_version,
            prepare=lambda folder: prepare_b(folder, history)))
        assert wait_port(ui_a) and wait_port(ui_b), "a node did not start"
        base = f"http://127.0.0.1:{ui_a}"
        with sync_playwright() as p:
            browser = p.chromium.launch()
            # (the board is read before setup_changes gives it another prompt, which the
            # simulated board doesn't show: its snapshots come out of the read)
            if "bootenv" in args.pages:
                ctx, page = signed_in(browser, base, "admin")
                setup_bootenv(page)
                ctx.close()
            if "changes" in args.pages:
                setup_changes(browser, base)
            tokens = {}
            if "lab" in args.pages:
                ctx, page = signed_in(browser, base, "admin")
                tokens = setup_lab(page, base)
                ctx.close()
            for lang in args.lang:
                ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                                          device_scale_factor=1,
                                          locale={"en": "en-GB", "tr": "tr-TR"}[lang])
                capture(ctx.new_page(), base, lang,
                        args.out if lang == "en" else os.path.join(args.out, lang),
                        ui_b, console=bool(gps), pages=args.pages, tokens=tokens)
                ctx.close()
            browser.close()
    except BaseException:
        for name in ("a", "b"):   # (what the nodes said, for the failure)
            with contextlib.suppress(OSError), \
                    open(os.path.join(tmp, name, "out.log"), encoding="utf-8",
                         errors="replace") as fh:
                print(f"--- node {name}:\n" + "".join(fh.readlines()[-60:]), file=sys.stderr)
        raise
    finally:
        for proc in nodes + ([socat] if socat else []):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if stop is not None:
            stop.set()
        if stop_board is not None:
            stop_board()
        shutil.rmtree(tmp, ignore_errors=True)
        if archive:
            shutil.rmtree(archive, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
