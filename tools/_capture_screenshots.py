"""Developer helper: refresh docs/screenshots/* from the running UI via Playwright.

    pip install playwright && python -m playwright install chromium
    python tools/_capture_screenshots.py [--lang en tr] [--out docs/screenshots]
                                         [--pages main can] [--as-version X.Y.Z]

Starts TWO ser2netweb nodes that share a cluster key, so the dashboard's LAN cluster panel
shows a real multi-host view, with demo mappings and accounts only (no real names,
addresses or devices: one mapping reads a socat PTY fed with made-up NMEA sentences, the
others are stopped). For each language (the English images in --out, the Turkish ones in
--out/tr for README.md and docs/tr/REHBER.md) it captures the sign-in page, the dashboard,
the LAN cluster panel, a new mapping's form, the console in its hex view, Settings →
Notifications and the Fleet updates page — at 1280 px and device scale 1, panels as single elements, so they can be
read at README size and keep the repository small. --pages history takes the traffic
history: a Modbus gateway's History tab (its events, decoded) from a history written
before the node starts (made-up traffic of a made-up master), and Settings → Traffic
history. --as-version shows that version in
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
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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


def demo_mappings(gps_device: str, mapping_port: int) -> list[dict]:
    return [
        {"name": "PLC-1", "enabled": False, "serial": {"port": "COM3", "baudrate": 9600},
         "network": {"mode": "server", "protocol": "rfc2217", "bind_ip": "0.0.0.0",
                     "port": 4001}},
        {"name": "Scale-2", "enabled": False, "serial": {"port": "/dev/ttyUSB0", "baudrate": 19200},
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


# the Modbus gateway's id (the History tab's address) and its history (made-up traffic)
HISTORY_GW = "d3m0modbusgw"


def write_history_demo(folder: str) -> None:
    """A history of the Modbus gateway in <data>/history/ before the node starts: a master
    polls two units over a few minutes (one of them once answers with an exception), an
    operator looks at the line from the web console; the node goes on writing it."""
    from ser2netweb.engine.modbus import rtu_wrap
    from ser2netweb.history.store import HistoryStore

    now = time.time_ns()
    clock = {"t": now - 25 * 60 * 10**9}

    def wall() -> int:
        clock["t"] += 7_000_000
        return clock["t"]

    st = HistoryStore(os.path.join(folder, "history", f"m-{HISTORY_GW}"), f"m-{HISTORY_GW}",
                      limit=100 * 1024 * 1024, label="Modbus-GW", kind="mapping",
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


def prepare_a(folder: str, can: bool, history: bool) -> None:
    """The files the first node reads at start: the CAN database, the gateway's history."""
    if can:
        write_can_db(folder)
    if history:
        write_history_demo(folder)


def write_can_db(folder: str) -> None:
    """The demo database in the first bus's folder (<data>/can/<id>/db/) before the node
    starts: the config attaches it, so it is read at start."""
    path = os.path.join(folder, "can", CAN_A, "db")
    os.makedirs(path)
    with open(os.path.join(path, CAN_DB), "w", encoding="utf-8") as fh:
        fh.write(DEMO_DBC)


DEMO_MAPPINGS_B = [
    {"name": "Robot-arm", "enabled": False, "serial": {"port": "/dev/ttyACM0", "baudrate": 115200},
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
            pages: list[str]) -> None:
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
    shot("02-dashboard.png")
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
    page.wait_for_selector("#form-panel input[name=mqtt_base_topic]")
    page.fill("#form-panel input[name=name]", "PLC-2")
    page.wait_for_timeout(400)
    shot("03-add-mapping.png", "#form-panel")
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
    """The Modbus gateway's History tab (its events, the Modbus fields decoded) and
    Settings → Traffic history."""
    page.goto(f"{base}/")
    page.wait_for_selector("table.grid")
    page.click(f"#m-{HISTORY_GW}-history")
    page.wait_for_function("() => { const b = document.querySelector('#form-panel "
                           "[data-h-sessions]'); return b && !b.textContent.includes('…'); }")
    page.click("#form-panel [data-h-tab=events]")
    page.wait_for_selector("#form-panel [data-h-events] .h-modbus")
    page.wait_for_timeout(500)
    shot("08-history.png", "#form-panel",
         css="#form-panel .history-scroll { max-height: 520px; }")
    page.goto(f"{base}/settings")
    page.wait_for_load_state("networkidle")
    shot("09-settings-history.png", "#traffic-history")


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
    speed.wait_for()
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
    # the form: the adapter and the bit timing, the advanced part open with TDC (tdco as
    # the Bit timing tab suggests it for 2 Mbit/s)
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
         hide="#can-form > fieldset:nth-of-type(n+3)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--lang", nargs="+", default=["en", "tr"], choices=["en", "tr"])
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "screenshots"))
    ap.add_argument("--pages", nargs="+", default=["main", "can", "history"],
                    choices=["main", "can", "history"],
                    help="main: the sign-in, dashboard, cluster, console, mapping form and "
                         "Settings shots; can: the CAN pages; history: a History tab and "
                         "Settings → Traffic history")
    ap.add_argument("--as-version", default="", help="the version the UI shows")
    args = ap.parse_args()
    tmp = tempfile.mkdtemp(prefix="ser2net_shots_")
    ui_a, ui_b, mapping_port = free_port(), free_port(), free_port()
    cluster = {"enabled": True, "key": CLUSTER_KEY,
               "discovery_port": free_port(socket.SOCK_DGRAM)}
    can = "can" in args.pages
    history = "history" in args.pages
    socat, stop, gps = start_gps(tmp) if "main" in args.pages else (None, None, "")
    nodes = []
    try:
        nodes.append(start_node(tmp, "a", {
            "admin_ui": {"bind_ip": "0.0.0.0", "port": ui_a, "node_name": "gateway-a"},
            "users": users(),
            "cluster": cluster, "mappings": demo_mappings(gps, mapping_port),
            "can_buses": demo_can_buses() if can else []}, args.as_version,
            prepare=lambda folder: prepare_a(folder, can, history)))
        nodes.append(start_node(tmp, "b", {
            "admin_ui": {"bind_ip": "0.0.0.0", "port": ui_b, "node_name": "gateway-b"},
            "users": users()[:1],
            "cluster": cluster, "mappings": DEMO_MAPPINGS_B}, args.as_version))
        assert wait_port(ui_a) and wait_port(ui_b), "a node did not start"
        base = f"http://127.0.0.1:{ui_a}"
        with sync_playwright() as p:
            browser = p.chromium.launch()
            for lang in args.lang:
                ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                                          device_scale_factor=1)
                capture(ctx.new_page(), base, lang,
                        args.out if lang == "en" else os.path.join(args.out, lang),
                        ui_b, console=bool(gps), pages=args.pages)
                ctx.close()
            browser.close()
    finally:
        for proc in nodes + ([socat] if socat else []):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if stop is not None:
            stop.set()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
