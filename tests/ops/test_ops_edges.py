"""Small operational edges:

  * the event loop watchdog: SER2NETWEB_LOOP_WATCHDOG=0 is off (said at start-up), a
    value that is no number of seconds is said and the default used; a heartbeat held up
    by a blocking call is logged once a minute, and counted each time;
  * --healthcheck: an instance that answers something else than "ok" is unhealthy, with
    what it answered, and the other scheme is not tried then;
  * the UI language from Accept-Language: a quality that is no number counts as 0.

Run: python3 tests/ops/test_ops_edges.py
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb import healthcheck, i18n, watchdog

TMP = os.environ.get("TMPDIR") or None


async def _watchdog_lines(env):
    lines: list[str] = []
    dog = watchdog.start(TMP or tempfile.gettempdir(), lines.append, env=env)
    try:
        return dog, lines
    finally:
        await dog.stop()


def test_watchdog_settings():
    dog, lines = asyncio.run(_watchdog_lines({watchdog.ENV: "0"}))
    assert lines == [f"event loop watchdog: off ({watchdog.ENV}=0)"], lines
    assert dog.limit_s == 0 and dog._thread is None, "off: no watching thread"
    dog, lines = asyncio.run(_watchdog_lines({watchdog.ENV: "ninety"}))
    assert lines[0] == (f"WARNING: {watchdog.ENV}='ninety' is not a number of seconds (0 = off, "
                        "at most 86400) — the event loop watchdog uses 90 s"), lines
    assert lines[1].startswith("event loop watchdog: on — ser2netweb exits"), lines
    assert dog.limit_s == watchdog.DEFAULT_LIMIT_S
    for raw in ("-1", "86401", "nan"):
        assert watchdog.limit_from_env({watchdog.ENV: raw})[0] == watchdog.DEFAULT_LIMIT_S
    assert watchdog.limit_from_env({watchdog.ENV: "86400"}) == (86400.0, "")
    print("loop watchdog: =0 off (no thread), a bad value said and 90 s used  OK")


async def _held_up():
    lines: list[str] = []
    old = (watchdog.BEAT_S, watchdog.SLOW_BEAT_S)
    watchdog.BEAT_S, watchdog.SLOW_BEAT_S = 0.05, 0.2
    dog = watchdog.LoopWatchdog(TMP or tempfile.gettempdir(), lines.append, 0)
    try:
        dog.start()
        await asyncio.sleep(0.12)
        for _ in range(2):
            time.sleep(0.35)  # a blocking call on the loop
            end = time.monotonic() + 5
            before = dog.slow_beats
            while dog.slow_beats == before and time.monotonic() < end:
                await asyncio.sleep(0.02)
        return dog, lines
    finally:
        watchdog.BEAT_S, watchdog.SLOW_BEAT_S = old
        await dog.stop()


def test_held_up_heartbeat():
    dog, lines = asyncio.run(_held_up())
    assert dog.slow_beats == 2, dog.slow_beats
    assert len(lines) == 1 and lines[0].startswith("event loop: held up for "), lines
    assert lines[0].endswith(" s (the mappings and the web UI waited meanwhile)"), lines
    assert dog.lag >= 0.2, dog.lag
    print("a held-up heartbeat: counted every time, logged once a minute  OK")


class _Answer(http.server.BaseHTTPRequestHandler):
    body = b"starting"

    def do_GET(self):
        self.server.asked.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *a):
        pass


def test_healthcheck_wrong_answer():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Answer)
    srv.asked = []
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    d = tempfile.mkdtemp(prefix="s2n_hc_", dir=TMP)
    old_env = {k: os.environ.pop(k, None) for k in ("SER2NETWEB_BIND_IP", "SER2NETWEB_PORT",
                                                    "SER2NET_BIND_IP", "SER2NET_PORT")}
    try:
        path = os.path.join(d, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"admin_ui": {"bind_ip": "0.0.0.0", "port": srv.server_port}}, fh)
        ok, msg = healthcheck.check(path, timeout=3)
        url = f"http://127.0.0.1:{srv.server_port}/healthz"
        assert (ok, msg) == (False, f"unhealthy: {url} answered b'starting'"), (ok, msg)
        assert srv.asked == ["/healthz"], srv.asked  # the other scheme is not tried
        _Answer.body = b"ok\n"
        assert healthcheck.check(path, timeout=3) == (True, f"ok: {url}")
        _Answer.body = b"x" * 200
        ok, msg = healthcheck.check(path, timeout=3)
        assert not ok and msg.endswith(f"answered {b'x' * 20!r}"), msg  # (cut)
    finally:
        _Answer.body = b"starting"
        for k, v in old_env.items():
            if v is not None:
                os.environ[k] = v
        srv.shutdown()
        srv.server_close()
        shutil.rmtree(d, ignore_errors=True)
    print("healthcheck: another answer than ok is unhealthy (quoted, cut), no second try  OK")


def test_language_quality_that_is_no_number():
    assert i18n.negotiate(None, "tr;q=abc, en;q=0.5") == "en"
    assert i18n.negotiate(None, "tr;q=x") == i18n.DEFAULT
    assert i18n.negotiate(None, "tr;q=0.9, en;q=0.8") == "tr"
    assert i18n.negotiate(None, "en;q=, tr") == "tr"
    print("Accept-Language: a quality that is no number counts as 0  OK")


def main():
    test_watchdog_settings()
    test_held_up_heartbeat()
    test_healthcheck_wrong_answer()
    test_language_quality_that_is_no_number()
    print("\nPASS: watchdog, healthcheck and language edges")


if __name__ == "__main__":
    main()
