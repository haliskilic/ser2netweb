"""What the tests of the CAN signals (signals, rest-bus simulation, alerts, MQTT) share: a
database whose node SIM sends three cyclic messages (20, 50 and 100 ms), an event message
and a CAN FD one, and whose node DUT sends one; a hub on the simulated bus; waiting."""
from __future__ import annotations

import logging
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.decode import dbc
from ser2netweb.can.hub import CanHub

RATE = 125000
LOG = logging.getLogger("test_can_signals")

DBC = """VERSION ""

NS_ :

BS_:

BU_: SIM DUT GW

BO_ 256 Fast: 8 SIM
 SG_ Counter : 0|4@1+ (1,0) [0|15] "" DUT
 SG_ Speed : 8|16@1+ (0.1,0) [0|6553.5] "km/h" DUT
 SG_ Mode : 24|2@1+ (1,0) [0|3] "" DUT
 SG_ Crc : 56|8@1+ (1,0) [0|255] "" DUT

BO_ 257 Medium: 8 SIM
 SG_ Temp : 0|8@1+ (1,-40) [-40|215] "degC" DUT
 SG_ Level : 8|8@1+ (0.5,0) [0|100] "%" DUT
 SG_ Seq : 48|4@1+ (1,0) [0|15] "" DUT
 SG_ Sum : 56|8@1+ (1,0) [0|255] "" DUT

BO_ 258 Slow: 4 SIM
 SG_ Flag : 0|1@1+ (1,0) [0|1] "" DUT
 SG_ Value : 8|16@1- (1,0) [-1000|1000] "" DUT

BO_ 259 Event: 2 SIM
 SG_ Code : 0|8@1+ (1,0) [0|255] "" DUT

BO_ 512 DutStatus: 8 DUT
 SG_ State : 0|8@1+ (1,0) [0|255] "" SIM
 SG_ Voltage : 8|16@1+ (0.01,0) [0|600] "V" SIM

BO_ 2566844926 Wide: 12 SIM
 SG_ X : 0|8@1+ (1,0) [0|255] "" DUT

BA_DEF_ BO_  "GenMsgCycleTime" INT 0 65535;
BA_DEF_ SG_  "GenSigStartValue" INT 0 65535;
BA_DEF_ BO_  "VFrameFormat" ENUM  "StandardCAN","ExtendedCAN","reserved","J1939PG","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","StandardCAN_FD","ExtendedCAN_FD";
BA_DEF_DEF_  "GenMsgCycleTime" 0;
BA_DEF_DEF_  "GenSigStartValue" 0;
BA_DEF_DEF_  "VFrameFormat" "StandardCAN";
BA_ "GenMsgCycleTime" BO_ 256 20;
BA_ "GenMsgCycleTime" BO_ 257 50;
BA_ "GenMsgCycleTime" BO_ 258 100;
BA_ "GenMsgCycleTime" BO_ 512 100;
BA_ "GenMsgCycleTime" BO_ 2566844926 100;
BA_ "VFrameFormat" BO_ 2566844926 15;
BA_ "GenSigStartValue" SG_ 256 Speed 500;
BA_ "GenSigStartValue" SG_ 257 Temp 60;
VAL_ 256 Mode 0 "Off" 1 "Eco" 2 "Sport" 3 "Invalid" ;
"""

_cache: dict[str, dbc.Database] = {}


def load_db(text: str = DBC) -> dbc.Database:
    """The database of `text` (through the parser process, once per text)."""
    if text not in _cache:
        _cache[text] = dbc.load(text.encode(), "dbc")
    return _cache[text]


def wait(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


def bus_config(name: str, *, bus=None, tx=None, **extra) -> CanBusConfig:
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": False, **(bus or {})},
         "tx": {"enabled": True, **(tx or {})}, **extra}
    return CanBusConfig.from_dict(d)


def make_hub(name: str, *, start: bool = True, data_dir: str = "", audit=None,
             **kw) -> CanHub:
    hub = CanHub(bus_config(name, **kw), log=LOG, audit=audit, data_dir=data_dir)
    hub.reopen_s = 0.1
    if start:
        hub.start()
        assert wait(lambda: hub.state == "running", 5), hub.snapshot()
    return hub
