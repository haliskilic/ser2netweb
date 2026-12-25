"""Notifications on traffic content end to end, over a socat PTY pair (no hardware needed).

A running TCP mapping with content rules: what the device sends (a text split over two
writes, hex bytes split over two reads) and what a TCP client sends to the device are
matched by the real bridge's traffic monitor, logged and delivered as content_match with
the JSON payload; a restart of the mapping (a new runner) is followed; a catastrophic
regular expression ((a+)+$, stored by hand) on a long line is stopped in the worker process
and switched off while the bridge, the event loop and the other rules go on.

Run: python3 tests/history/test_content_alerts_e2e.py
"""
import asyncio
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import free_port

from tests.history.test_content_alerts import LoopLag

from ser2netweb import contentwatch, notify
from ser2netweb.config import AppConfig, ContentRule, MappingConfig, NotificationSettings
from ser2netweb.contentwatch import ContentWatch
from ser2netweb.engine.supervisor import Supervisor


async def start_socat():
    proc = await asyncio.create_subprocess_exec(
        "socat", "-d", "-d", "pty,raw,echo=0", "pty,raw,echo=0",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    devs = []
    while len(devs) < 2:
        line = await proc.stderr.readline()
        if not line:
            raise RuntimeError("socat did not report PTYs")
        if m := re.search(rb"PTY is (\S+)", line):
            devs.append(m.group(1).decode())
    return proc, devs[0], devs[1]


class State:
    def __init__(self, mapping, supervisor):
        self.config = AppConfig.from_dict({})
        self.config.mappings = [mapping]
        self.config.notifications = NotificationSettings.from_dict({
            "enabled": True, "events": ["content_match"], "repeat_s": 3600,
            "webhook_url": "https://example.invalid/hook"})
        self.supervisor = supervisor
        self.logs = []
        self.cluster = None
        self.data_dir = tempfile.gettempdir()   # (the notifier's look at the free space)

    def log(self, msg):
        self.logs.append(msg)

    def make_mapping_logger(self, m):
        return lambda msg: self.log(f"[{m.name}] {msg}")


async def wait_for(cond, seconds):
    for _ in range(int(seconds / 0.05)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


async def main():
    import serial
    contentwatch.CHECK_S = 0.2
    proc, dev_a, dev_b = await start_socat()
    sup = Supervisor(logger=lambda m: None)
    port = free_port()
    m = MappingConfig.from_dict({
        "id": "ca1", "name": "boiler", "serial": {"port": dev_a},
        "network": {"protocol": "raw", "bind_ip": "127.0.0.1", "port": port},
        "options": {"content_rules": [
            {"name": "Alarm", "match": "regex", "pattern": r"ALARM (\d+)", "min_interval_s": 1},
            {"name": "Frame", "match": "hex", "pattern": "02 FF 10 03", "min_interval_s": 1},
            {"name": "Reboot", "pattern": "reboot", "direction": "to_device",
             "min_interval_s": 1}]}})
    m.validate_input()
    state = State(m, sup)
    n = notify.Notifier(state)
    state.notifier = n
    sent = []

    async def deliver(event, mapping_name, detail, settings=None, warnings=None, extra=None):
        sent.append((event, mapping_name, detail, extra))
        return []
    n.deliver = deliver
    cw = ContentWatch(state)
    device = None
    try:
        ok, msg = await sup.apply_mapping(m)
        assert ok, msg
        device = serial.Serial(dev_b, timeout=0)
        assert await wait_for(lambda: sup.status("ca1").get("state") == "running", 5)
        await n.start()
        await cw.start()
        # (once the port reads: what is written before it is open may be flushed)
        for _ in range(50):
            await asyncio.to_thread(device.write, b"hello\r\n")
            if await wait_for(lambda: sup.status("ca1").get("bytes_in"), 0.2):
                break
        await asyncio.to_thread(device.write, b"boot ok\r\nAL")
        await asyncio.sleep(0.3)
        await asyncio.to_thread(device.write, b"ARM 42 high\r\n")
        assert await wait_for(lambda: sent, 6), state.logs
        event, name, detail, extra = sent[0]
        assert (event, name, extra["rule"], extra["direction"], extra["excerpt"]) == (
            "content_match", "boiler", "Alarm", "from_device", "ALARM 42 high"), sent[0]
        assert "rule 'Alarm' (regex) matched what the device sent at " in detail, detail
        assert any("[boiler] content rule 'Alarm' matched what the device sent: ALARM 42 high"
                   == ln for ln in state.logs), state.logs
        print(f"a text split over two writes: content_match ({extra['excerpt']!r})  OK")

        await asyncio.to_thread(device.write, b"\x00\x02\xff")
        await asyncio.sleep(0.3)
        await asyncio.to_thread(device.write, b"\x10\x03\x04")
        assert await wait_for(lambda: len(sent) >= 2, 6), sent
        extra = sent[1][3]
        assert (extra["rule"], extra["excerpt_format"]) == ("Frame", "hex") and \
            extra["excerpt"].endswith("68 69 67 68 0D 0A 00 [02 FF 10 03] 04"), extra
        print(f"hex bytes split over two reads: content_match ({extra['excerpt']!r})  OK")

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"status\r\nreboot now\r\n")
        await writer.drain()
        assert await wait_for(lambda: len(sent) >= 3, 6), sent
        extra = sent[2][3]
        assert (extra["rule"], extra["direction"], extra["excerpt"]) == (
            "Reboot", "to_device", "reboot now"), extra
        assert "matched what was sent to the device" in sent[2][2]
        assert await asyncio.to_thread(device.read, 64) == b"status\r\nreboot now\r\n"
        writer.close()
        print("what a TCP client sends to the device: content_match (to_device)  OK")

        # a restart of the mapping: a new runner, which the rules follow
        ok, msg = await sup.apply_mapping(m)
        assert ok, msg
        assert await wait_for(lambda: sup.status("ca1").get("state") == "running", 5)
        await asyncio.sleep(0.6)   # (CHECK_S: the monitor goes onto the new runner)
        await asyncio.sleep(1.1)   # (the rule's interval)
        await asyncio.to_thread(device.write, b"ALARM 7\r\n")
        assert await wait_for(lambda: len(sent) >= 4, 6), (sent, state.logs)
        assert sent[3][3]["excerpt"] == "ALARM 7", sent[3]
        print("after a restart of the mapping (a new runner): still matched  OK")

        # a catastrophic regular expression (stored by hand: an edit refuses it) on a long
        # line: the worker stops it (a strike each time, the third switches the rule off),
        # the bridge and the event loop go on, and the other rules keep matching
        m.options.content_rules.insert(0, ContentRule(name="Bad", match="regex",
                                                      pattern="(a+)+$", min_interval_s=1))
        await asyncio.sleep(1.5)   # (CHECK_S, and the rules' interval)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0.2)
        lag = LoopLag()
        before = len(sent)
        for k in (1, 2, 3):
            line = b"a" * 3000 + b"b\r\nALARM " + str(7 + k).encode() + b"\r\n"
            await asyncio.to_thread(device.write, line)
            got = await asyncio.wait_for(reader.readexactly(len(line)), 5)
            assert got == line, "the bridge passed the traffic on"
            if k < 3:
                assert await wait_for(lambda: sum(
                    "content rule 1 (Bad): one search of a line took" in ln
                    for ln in state.logs) >= k, 10), state.logs
                assert m.options.content_rules[0].enabled is True
        assert await wait_for(lambda: m.options.content_rules[0].enabled is False, 10), \
            state.logs
        assert await wait_for(lambda: any(s[3]["rule"] == "Alarm" for s in sent[before:]),
                              6), sent
        worst = lag.stop()
        assert worst < 0.25, f"the event loop was held up {worst:.2f} s"
        assert any(ln.startswith("[boiler] content rule 1 (Bad) was switched off: one search")
                   for ln in state.logs), state.logs
        assert "one search of a line took" in m.options.content_rules[0].disabled_reason
        writer.close()
        print(f"(a+)+$ on a 3000-character line, three times: switched off by the worker, "
              f"the TCP client "
              f"got the traffic, ALARM still matched, the event loop was held up "
              f"{worst * 1000:.0f} ms at most  OK")
    finally:
        await cw.stop()
        await n.stop()
        await sup.stop_all()
        if device is not None:
            device.close()
        proc.terminate()
        await proc.wait()
    print("\nPASS: content rules over a PTY")


if __name__ == "__main__":
    asyncio.run(main())
