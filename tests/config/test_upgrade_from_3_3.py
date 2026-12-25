"""Upgrading a v3.3.1 install: its config.json and data folder keep working, nothing is lost.

tests/fixtures/config-3.3.1.json was written by the real v3.3.1 code
(tests/make_config_fixture.py): the 3.2.0 fixture as 3.3.1 upgraded it, with what 3.3
added switched on — the updates section (mode auto, a source of every kind: a folder, a web
server, a cluster node and GitHub; a check every 12 hours; a weekend maintenance window
that catches up after a missed one; no comparison with GitHub; installs a cluster peer
asks for) and the update notification events — and an account made by 3.3.1. This test
runs tests/config/test_upgrade_from_3_2.py's checks on it (it loads, validates, notes nothing and
saves back as it was but for the version that wrote it; the server boots on it and leaves
it as it is, keeps every value through a save, takes the old passwords and tokens and has
the CAN buses), and:
  * the update check runs with those settings (GET /api/v1/updates: mode auto, the next
    window on a Saturday or Sunday at 03:30; 3.5.0's update ring: the main ring without a
    wait, its gate open), and Settings -> Updates shows them as saved.

Run: python3 tests/config/test_upgrade_from_3_3.py
"""
import html
import os
import re
import time

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser
from tests.config.test_upgrade_from_3_2 import ACCOUNTS, TOKEN, call, run

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(HERE, "fixtures", "config-3.3.1.json")
SOURCES = ["folder /srv/ser2netweb-updates", "url https://updates.example.invalid/ser2netweb/",
           "peer gw-line-1", "github"]


def check_updates(base: str, boot: dict) -> None:
    assert boot["updates"]["mode"] == "auto", boot["updates"]
    st, doc = call(base, "GET", "/api/v1/updates", TOKEN)
    assert st == 200 and doc["mode"] == "auto", (st, doc)
    window = doc["install"]["auto"]["window"]
    assert window["missed"] == "at-start" and window["next_at"], window
    # (3.5.0's update rings: the main ring without a wait, the gate open as before)
    ring = doc["install"]["auto"]["ring"]
    assert (ring["ring"], ring["wait_days"], ring["gate"]) == ("main", 0, "open"), ring
    begins = time.localtime(window["next_at"])
    assert (begins.tm_wday in (5, 6) and (begins.tm_hour, begins.tm_min) == (3, 30)), \
        time.strftime("%a %H:%M", begins)
    admin = Browser(base)
    admin.login(*ACCOUNTS[0])
    st, _h, page = admin.get("/settings")
    assert st == 200
    sources = re.search(r'name="updates_sources"[^>]*>([^<]*)</textarea>', page)
    # (on Windows the Linux folder is no full path: not in the form, said in a warning,
    # kept in config.json as it was)
    want = [s for s in SOURCES if not s.startswith("folder /")] if os.name == "nt" \
        else SOURCES
    assert sources and html.unescape(sources.group(1)).split("\n") == want, \
        sources and sources.group(1)
    if os.name == "nt":
        banner = page.split('id="update-elsewhere"', 1)[-1].split("</div>", 1)[0]
        assert 'id="update-elsewhere"' in page and "/srv/ser2netweb-updates" in banner, \
            page[-1500:]
    assert re.search(r'<option value="auto"[^>]*selected', page), "mode auto"
    assert 'name="updates_check_every_h" min="1" max="168" value="12"' in page
    assert 'name="updates_start" value="03:30"' in page and \
        'name="updates_length_min" min="15" max="1440" value="90"' in page
    days = re.findall(r'name="updates_day_(\w+)" checked', page)
    assert days == ["sat", "sun"], days
    assert re.search(r'<option value="at-start"[^>]*selected', page), "missed: at-start"
    assert not re.search(r'name="updates_require_github_match" checked', page)
    assert re.search(r'name="updates_allow_peer_install" checked', page)
    assert re.search(r'<option value="main"[^>]*selected', page) and \
        'name="updates_ring_wait_days" min="0" max="60" value="0"' in page, "main ring, 0"
    print("updates: the check runs in mode auto with the weekend window (03:30), the main "
          "ring without a wait, and Settings -> Updates shows every source and setting as "
          "3.3.1 saved them  OK")


def main() -> None:
    run(FIXTURE, "3.3.1", ACCOUNTS + (("upd33", "new-in-3.3.1-pass-1"),), check_updates)
    print("\nPASS: upgrade from a v3.3.1 config and data folder")


if __name__ == "__main__":
    main()
