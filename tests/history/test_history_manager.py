"""The traffic history of every line (ser2netweb/history/manager.py) and its settings
(config.json's `history` section, config.HistorySettings).

Checked:
  * the section: a config.json without it gives 100 MB for every line and is written back
    without it (the 3.4.0 fixture too); sizes outside 1..100000 MB are brought into range
    and unusable entries left out, each with a note, never refused; validate() and the
    edit helpers refuse what is no setting; it is written only when not the default, and
    a release before 3.6.0 that drops it leaves it in the newest backup;
  * the manager on an AppState: a store per line whose history is on, none for one that is
    off; the Line handle forwards to the store and does nothing without one; a renamed
    line's manifest takes the new name; a line deleted live closes its store and keeps
    its folder (manifest deleted=true, label kept), listed as deleted, and comes back with
    the line; set_default / set_line write config.json (through write_config), put a
    LINE_EVENT by the admin into each line they change and an audit record; off keeps
    what was recorded, on again goes on; delete() clears a line that records (MARK) and
    deletes a gone line's folder with its settings entry; totals() against the disk;
    verify() is kept for lines(); what is no line is refused;
  * a backup restore leaves the history settings as they are (an older backup's smaller
    sizes would delete history) unless "also restore traffic-history settings" is ticked;
    then a smaller size is recorded like an admin's change: a LINE_EVENT and a MARK by the
    admin in the line, audit records naming the backup; the preview offers the box;
  * chain heads: appended to anchors.log on request (only those that moved), hourly and at
    close, with one audit record of its length and SHA-256; read back at start, and a
    change to anchors.log found against the audit record; verify() checks the line against
    the newest one, so the newest segments, or all of a line's files, removed while
    ser2netweb was stopped are found; deleting a line's history resets its head, so a
    folder made again is not checked against the old one;
  * readers: kept for the lines read last, idle ones let go, made without a look at a file;
  * close: traffic still queued when its time is nearly up is counted (a GAP "shutdown")
    and the segment closed with its footer; a closed pool takes no store;
  * the engine: start_engine opens the stores before the mappings start, stop_engine
    closes them after the mappings and CAN buses have stopped.

Run: python3 tests/history/test_history_manager.py
"""
import asyncio
import copy
import json
import logging
import os
import random
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import free_port

from ser2netweb import storage
from ser2netweb.config import (HISTORY_MB_MAX, AppConfig, ConfigError, ConfigStore,
                               HistorySettings, history_line_entry, history_mb)
from ser2netweb.history import manager as manager_module
from ser2netweb.history import records as R
from ser2netweb.history.manager import READERS_MAX, bus_key, mapping_key
from ser2netweb.history.reader import (HistoryReader, anchor_text, anchors_digest_text,
                                       anchors_log, chained_lines, line_hash,
                                       parse_anchors_digest, read_anchors, reset_text)
from ser2netweb.history.store import HistoryStore
from ser2netweb.history.segment import list_segments, read_manifest
from ser2netweb.state import AppState
from ser2netweb.web import auth
from ser2netweb.web.server import build_app

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
A, B = "a00000000001", "b00000000001"


def mapping(mid: str, name: str, port: int) -> dict:
    return {"id": mid, "name": name, "enabled": False, "serial": {"port": f"/dev/s2n-hist-{mid}"},
            "network": {"port": port}}


def bus(bid: str, name: str) -> dict:
    return {"id": bid, "name": name, "adapter": {"backend": "sim", "channel": "sim0"}}


def _close_loggers() -> None:
    for name in list(logging.root.manager.loggerDict):
        if name == "ser2net" or name.startswith("ser2net."):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)


def plain(attrs: dict) -> dict:
    """A record's attrs without the steady-clock stamp of control records."""
    return {k: v for k, v in attrs.items() if k != "mono_ns"}


MB = 1024 * 1024


class Env:
    def __init__(self, config: dict) -> None:
        self.dir = tempfile.mkdtemp(prefix="s2n_hist_mgr_")
        self.store = ConfigStore(os.path.join(self.dir, "config.json"))
        cfg = AppConfig.from_dict(config)
        self.store.save(cfg)
        self.state = AppState(self.store, cfg)
        self.loop = asyncio.new_event_loop()

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def saved(self) -> dict:
        with open(self.store.path, encoding="utf-8") as fh:
            return json.load(fh)

    def events(self, key: str, **kw) -> list:
        with HistoryReader(os.path.join(self.state.history.folder, key)) as r:
            return list(r.iter_events(**kw))

    def audit(self) -> list:
        """The admin's history records (not the chain heads' bookkeeping)."""
        return [r for r in self.state.read_audit() if r["action"].startswith("history")
                and r["action"] != "history_anchors"]

    def close(self) -> None:
        self.run(self.state.history.close())
        self.loop.close()
        _close_loggers()
        shutil.rmtree(self.dir, ignore_errors=True)


# ---------------------------------------------------------------------------- the section
def test_settings_section():
    cfg = AppConfig.from_dict({})
    assert cfg.history == HistorySettings() and cfg.history.limit_mb("m-x") == 100
    assert "history" not in cfg.to_dict() and cfg.load_notes == []
    with open(os.path.join(HERE, "fixtures", "config-3.4.0.json"), encoding="utf-8") as fh:
        old = json.load(fh)
    old.pop("updates", None)   # (its Linux update folder is noted on Windows: not this test's)
    cfg = AppConfig.from_dict(copy.deepcopy(old))
    assert cfg.history == HistorySettings() and "history" not in cfg.to_dict()
    assert cfg.load_notes == [], cfg.load_notes
    # read as given, written back as given
    given = {"default_mb": 250, "lines": {mapping_key(A): {"mb": 5000}, bus_key("lab"): {"off": True}}}
    cfg = AppConfig.from_dict({"history": copy.deepcopy(given)})
    assert cfg.load_notes == [] and cfg.unknown_keys == []
    cfg.validate()
    assert cfg.to_dict()["history"] == given
    assert cfg.history.limit_mb(mapping_key(A)) == 5000
    assert cfg.history.limit_mb(bus_key("lab")) is None
    assert cfg.history.limit_mb(mapping_key(B)) == 250
    # never refused at load: brought into range or left out, with a note
    cfg = AppConfig.from_dict({"history": {
        "default_mb": 0, "colour": "red", "lines": {
            "m-ok_1": {"mb": 10 ** 9}, "m-../x": {"mb": 5}, "c-two": {"mb": 5, "off": True},
            "c-three": {"off": False}, "m-four": {"mb": "12"}, "m-five": "big"}}})
    h = cfg.history
    assert h.default_mb == 1 and h.lines == {"m-ok_1": {"mb": HISTORY_MB_MAX}, "m-four": {"mb": 12}}, h
    cfg.validate()
    notes = "\n".join(cfg.load_notes)
    for part in ("history.default_mb 0 is not 1..100000 MB: 1 is used",
                 "history.colour: not a setting of this version",
                 "history.lines.m-ok_1.mb 1000000000 is not 1..100000 MB: 100000 is used",
                 '"m-../x" is not the key of a mapping or a CAN bus',
                 "history.lines.c-two", "history.lines.m-five"):
        assert part in notes, (part, notes)
    cfg = AppConfig.from_dict({"history": ["nope"]})
    assert cfg.history == HistorySettings() and "is not an object" in cfg.load_notes[0]
    # not a number JSON can hold, or one past any float (NaN, Infinity, 1e400): the default,
    # with a note (never a traceback at start-up)
    for weird in ('NaN', 'Infinity', '-Infinity', '1e400'):
        cfg = AppConfig.from_dict(json.loads(
            f'{{"history": {{"default_mb": {weird}, "lines": {{"{mapping_key(A)}": '
            f'{{"mb": {weird}}}}}}}}}'))
        assert cfg.history.default_mb == 100, (weird, cfg.history)
        assert cfg.history.lines == {mapping_key(A): {"mb": 100}}, (weird, cfg.history)
        assert len(cfg.load_notes) == 2, cfg.load_notes
    # a whole number past any float (309+ digits): brought into range, no traceback
    cfg = AppConfig.from_dict(json.loads('{"history": {"default_mb": 1' + '0' * 400 + '}}'))
    assert cfg.history.default_mb == HISTORY_MB_MAX and cfg.load_notes, cfg.history
    # the edit helpers and validate()
    assert history_mb("40") == 40 and history_mb(HISTORY_MB_MAX) == HISTORY_MB_MAX
    for bad in (0, HISTORY_MB_MAX + 1, 1.5, True, "x", None):
        try:
            history_mb(bad)
        except ConfigError:
            continue
        raise AssertionError(f"history_mb({bad!r}) accepted")
    assert history_line_entry({}) == {} and history_line_entry({"off": False}) == {}
    assert history_line_entry({"off": True}) == {"off": True}
    assert history_line_entry({"mb": 7}) == {"mb": 7}
    for bad in ({"off": True, "mb": 3}, {"mb": 0}, {"off": "yes"}, {"size": 3}, [], "off"):
        try:
            history_line_entry(bad)
        except ConfigError:
            continue
        raise AssertionError(f"history_line_entry({bad!r}) accepted")
    for broken in (HistorySettings(default_mb=0), HistorySettings(lines={"x": {"mb": 1}}),
                   HistorySettings(lines={"m-a": {}})):
        try:
            broken.validate()
        except ConfigError:
            continue
        raise AssertionError(f"{broken} validated")
    print("the history section: none = 100 MB everywhere (the 3.4.0 fixture written back as "
          "it was), read as given, brought into range or left out with a note, edits "
          "checked  OK")


def test_older_release_drops_it():
    d = tempfile.mkdtemp(prefix="s2n_hist_down_")
    try:
        store = ConfigStore(os.path.join(d, "config.json"))
        cfg = AppConfig.from_dict({"history": {"default_mb": 20}})
        store.save(cfg)
        with open(store.path, encoding="utf-8") as fh:
            current = fh.read()
        assert json.loads(current)["history"] == {"default_mb": 20, "lines": {}}
        old = {k: v for k, v in json.loads(current).items() if k not in ("history", "written_by")}
        with open(store.path, "w", encoding="utf-8") as fh:
            json.dump(old, fh)   # what 3.5.x leaves: it does not know the key
        assert AppConfig.from_dict(old).history == HistorySettings()
        kept = AppConfig.from_dict(json.loads(store.read_backup(store.backup_names()[0])))
        assert kept.history.default_mb == 20
        # (and what a 3.5.x node reads of a 3.6 file: an unknown key, noted, not used)
        assert "history" not in AppConfig.from_dict(json.loads(current)).unknown_keys
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("history: dropped by a release before 3.6.0, still in the newest backup; written "
          "only when it is not the default  OK")


# ---------------------------------------------------------------------------- the manager
def test_lines_follow_the_configuration():
    # fixed port: the mappings are disabled, nothing listens
    env = Env({"mappings": [mapping(A, "PLC-1", 24101), mapping(B, "Scale", 24102)],
               "can_buses": [bus("lab", "lab-can")],
               "history": {"lines": {mapping_key(B): {"off": True}}}})
    st, h = env.state, env.state.history
    try:
        early = h.line(mapping_key(A))
        # no store yet: not attributed (never ser2netweb's own sid 0), nothing recorded
        assert not early.recording and early.open_session("raw") == R.SID_UNATTRIBUTED
        early.to_device(1, b"nobody records this")
        env.run(h.start())
        assert sorted(h._stores) == [bus_key("lab"), mapping_key(A)]
        assert h.store(mapping_key(B)) is None and early.recording
        line = h.line(mapping_key(A))
        assert line is early
        sid = line.open_session("raw", "10.0.0.9:4000", "bob", "operator")
        line.to_device(sid, b"\x01\x03")
        line.event("baud", user="bob", sid=sid, baud=19200)
        h.line(bus_key("lab")).can_rx([])
        h.store(bus_key("lab")).flush().result(60)
        snap = env.events(bus_key("lab"), types=["snapshot"])[0].attrs
        assert snap["kind"] == "can" and snap["label"] == "lab-can", snap
        assert snap["settings"]["adapter"] == {"backend": "sim", "channel": "sim0"}
        assert snap["settings"]["bus"]["bitrate"] == 500000, snap["settings"]
        # renamed: the manifest follows
        st.config.mappings[0].name = "PLC-1 (line 3)"
        env.run(h.sync())
        h.store(mapping_key(A)).flush().result(60)
        folder = os.path.join(h.folder, mapping_key(A))
        assert read_manifest(folder)["label"] == "PLC-1 (line 3)"
        # deleted live: the store closes, the folder stays (deleted, label kept)
        gone = st.config.mappings.pop(0)
        env.run(h.sync())
        assert h.store(mapping_key(A)) is None and not line.recording
        line.to_device(sid, b"after the delete")   # (does nothing)
        man = read_manifest(folder)
        assert man["deleted"] is True and man["label"] == "PLC-1 (line 3)", man
        listed = {i["key"]: i for i in env.run(h.lines())}
        a = listed[mapping_key(A)]
        assert a["deleted"] and a["label"] == "PLC-1 (line 3)" and a["used"] > 0 \
            and not a["recording"] and a["oldest"] is not None, a
        assert listed[mapping_key(B)]["off"] and listed[mapping_key(B)]["used"] == 0
        assert listed[bus_key("lab")]["recording"] and listed[bus_key("lab")]["limit_mb"] == 100
        evs = env.events(mapping_key(A))
        closes = [(e.sid, e.attrs["reason"]) for e in evs if e.type == R.SESSION_CLOSE]
        assert closes == [(sid, "shutdown")], closes
        assert b"after the delete" not in [e.data for e in evs]
        # back (a revert): the same folder, the ids go on
        st.config.mappings.insert(0, gone)
        env.run(h.sync())
        h.store(mapping_key(A)).flush().result(60)   # (the writer has begun)
        assert read_manifest(folder)["deleted"] is False
        assert line.recording and line.open_session("raw") == sid + 1
        # start() marks the folder of a line gone while it was stopped
        env.run(h.close())
        st.config.mappings.pop(0)
        env.run(h.start())
        assert read_manifest(folder)["deleted"] is True
    finally:
        env.close()
    print("the manager: a store per line that records; the Line handle; a rename, a live "
          "delete (folder kept, deleted=true, label) and the way back follow  OK")


def test_settings_changes():
    # fixed port: the mapping is disabled, nothing listens
    env = Env({"mappings": [mapping(A, "PLC-1", 24111)], "can_buses": [bus("lab", "lab-can")]})
    st, h = env.state, env.state.history
    try:
        env.run(h.start())
        sa = h.store(mapping_key(A))
        assert sa.limit == 100 * 1024 * 1024
        env.run(h.set_default(40, user="root", ip="10.0.0.1"))
        assert env.saved()["history"] == {"default_mb": 40, "lines": {}}
        assert sa.limit == 40 * 1024 * 1024 and h.store(bus_key("lab")).limit == sa.limit
        env.run(h.set_line(mapping_key(A), {"mb": 3}, user="root"))
        env.run(h.set_default(50, user="root"))    # (A keeps its own size)
        assert sa.limit == 3 * 1024 * 1024
        assert env.saved()["history"]["lines"] == {mapping_key(A): {"mb": 3}}
        sa.flush().result(60)
        limits = [e.attrs for e in env.events(mapping_key(A))
                  if e.type == R.LINE_EVENT and e.attrs["what"] == "history-limit"]
        assert [(x["user"], x["limit"]) for x in limits] == [
            ("root", 40 * 1024 * 1024), ("root", 3 * 1024 * 1024)], limits
        # off: the store closes, what it has stays; on again: it goes on
        env.run(h.set_line(mapping_key(A), {"off": True}, user="root"))
        assert h.store(mapping_key(A)) is None
        assert env.saved()["history"]["lines"][mapping_key(A)] == {"off": True}
        assert plain(env.events(mapping_key(A))[-1].attrs) == {"what": "history-off", "user": "root"}
        env.run(h.set_line(mapping_key(A), {}, user="root"))
        assert h.store(mapping_key(A)).limit == 50 * 1024 * 1024
        assert mapping_key(A) not in env.saved()["history"]["lines"]
        h.store(mapping_key(A)).flush().result(60)
        on = [plain(e.attrs) for e in env.events(mapping_key(A)) if e.type == R.LINE_EVENT][-1]
        assert on == {"what": "history-on", "user": "root", "limit": 50 * 1024 * 1024}, on
        assert [(r["action"], r["detail"], r["user"]) for r in reversed(env.audit())] == [
            ("history_default", "100 MB -> 40 MB", "root"),
            ("history_line", "m-a00000000001: default -> 3 MB", "root"),
            ("history_default", "40 MB -> 50 MB", "root"),
            ("history_line", "m-a00000000001: 3 MB -> off", "root"),
            ("history_line", "m-a00000000001: off -> default", "root")]
        # refused, nothing written
        before = env.saved()
        for call in (lambda: h.set_default(0), lambda: h.set_line("m-nope", {"mb": 3}),
                     lambda: h.set_line("../x", {}), lambda: h.set_line(mapping_key(A), {"mb": -1}),
                     lambda: h.delete("c-nope")):
            try:
                env.run(call())
            except ConfigError:
                continue
            raise AssertionError("accepted")
        assert env.saved() == before
        # verify, kept for lines(); totals against the disk
        result = env.run(h.verify(mapping_key(A)))
        assert result["ok"] and {i["key"]: i for i in env.run(h.lines())}[mapping_key(A)][
            "chain"] == "verified"
        t = env.run(h.totals())
        assert t["planned"] == 100 * 1024 * 1024 and t["used"] > 0, t
        real = storage.space
        storage.space = lambda _p: (10 * 1024 * 1024, 1024 ** 3)
        try:
            t = env.run(h.totals())
            assert not t["fits"] and t["short"] > 0, t
        finally:
            storage.space = real
        # delete: a line that records is cleared; a gone line's folder goes with its entry
        assert env.run(h.delete(mapping_key(A), user="root")) == "cleared"
        evs = env.events(mapping_key(A))
        assert [e.name for e in evs[:2]] == ["mark", "line_event"], [e.name for e in evs]
        env.run(h.set_line(bus_key("lab"), {"mb": 9}, user="root"))
        st.config.can_buses.clear()
        st.saved.can_buses.clear()   # (and the deletion saved: gone from the default too)
        env.run(h.sync())
        assert env.run(h.delete(bus_key("lab"), user="root", ip="10.0.0.2")) == "deleted"
        assert not os.path.exists(os.path.join(h.folder, bus_key("lab")))
        assert bus_key("lab") not in env.saved()["history"]["lines"]
        assert [(r["action"], r["ip"]) for r in env.audit()[:3]] == [
            ("history_delete", "10.0.0.2"), ("history_line", "local"), ("history_clear", "local")]
    finally:
        env.close()
    print("settings: the default and a line's own size or off, written at once, a "
          "LINE_EVENT by the admin and an audit record; refusals write nothing; verify kept; "
          "totals against the disk; delete clears or deletes  OK")


def test_backup_restore_keeps_the_history_settings():
    from tests.web.test_login_throttle import CSRF, call

    admin = {"username": "admin", "password_hash": auth.hash_password("restore-pass-1"),
             "role": "admin", "pwd_version": 1}
    # fixed port: the mapping is disabled, nothing listens
    env = Env({"mappings": [mapping(A, "PLC-1", 24141)], "users": [admin],
               "history": {"default_mb": 50, "lines": {mapping_key(A): {"mb": 1}}}})
    st, h, key = env.state, env.state.history, mapping_key(A)
    try:
        env.run(h.start())
        env.run(h.set_line(key, {}, user="root"))       # (backs up the 50 MB / 1 MB file)
        env.run(h.set_default(100, user="root"))
        names = st.store.backup_names()
        old = next(n for n in names if json.loads(st.store.read_backup(n)).get(
            "history", {}).get("lines"))
        assert st.config.history.limit_mb(key) == 100
        line = h.line(key)
        rng = random.Random(5)
        for _ in range(2000):
            line.from_device(rng.randbytes(1500))
        h.store(key).flush().result(60)
        app = build_app(st)
        cookie = auth.issue_session(st.config.secret_key, 3600, "admin", 1)
        headers = {"Content-Type": "application/x-www-form-urlencoded",
                   "Cookie": f"ser2net_csrf={CSRF}; ser2net_session={cookie}"}

        def post(fields: dict) -> str:
            status, _h, body = env.run(call(app, "POST", "/settings/backups/restore", fields,
                                            headers=headers))
            assert status == 303, (status, body[-400:])
            status, _h, page = env.run(call(app, "GET", "/settings", headers=headers))
            assert status == 200
            return page   # (with the restore's flash)

        def history_audit() -> list:
            return [(r["action"], r["detail"], r["user"]) for r in st.read_audit()
                    if r["action"] in ("history_default", "history_line")]

        before = history_audit()
        # without the box: the sizes stay
        body = post({"name": old})
        assert "Its traffic-history settings were not restored." in body
        assert st.config.history.limit_mb(key) == 100 and h.store(key).limit == 100 * 1024 * 1024
        assert "history" not in env.saved(), "(100 MB, no entry: the default, not written)"
        assert history_audit() == before
        # the preview offers it, with what it changes
        async def with_query(scope, receive, send):
            path, _q, query = scope["path"].partition("?")
            await app({**scope, "path": path, "raw_path": path.encode(),
                       "query_string": query.encode()}, receive, send)

        _st, _h, preview = env.run(call(with_query, "GET", f"/settings?restore={old}",
                                        headers=headers))
        assert 'name="history"' in preview and "Also restore its traffic-history settings" \
            in preview and f"{key} default → 1 MB" in preview, preview[-3000:]
        # with the box: the backup's sizes, recorded as an admin's change
        post({"name": old, "history": "on"})
        assert env.saved()["history"] == {"default_mb": 50, "lines": {key: {"mb": 1}}}
        assert h.store(key).limit == 1024 * 1024
        h.store(key).flush().result(60)
        evs = env.events(key)
        limit = [plain(e.attrs) for e in evs if e.type == R.LINE_EVENT
                 and e.attrs["what"] == "history-limit"]
        assert limit[-1] == {"what": "history-limit", "user": "admin", "limit": 1024 * 1024,
                             "was": 100 * 1024 * 1024}, limit
        marks = [e.attrs for e in evs if e.type == R.MARK]
        assert marks and marks[-1]["user"] == "admin" and marks[-1]["why"] == "limit", marks
        audited = history_audit()[:2]   # (newest first)
        assert ("history_line", f"{key}: default -> 1 MB (backup {old})", "admin") in audited
        assert ("history_default", f"100 MB -> 50 MB (backup {old})", "admin") in audited
    finally:
        env.close()
    print("backup restore: the history settings stay unless asked for; then a smaller size "
          "is a LINE_EVENT and MARK by the admin, and audit records naming the backup  OK")


def test_chain_heads():
    # fixed port: the mapping is disabled, nothing listens
    env = Env({"mappings": [mapping(A, "PLC-1", 24131)],
               "history": {"lines": {mapping_key(A): {"mb": 1}}}})
    h, key = env.state.history, mapping_key(A)
    path = os.path.join(h.folder, "anchors.log")

    def digests() -> list:
        return [r["detail"] for r in env.state.read_audit() if r["action"] == "history_anchors"]

    try:
        env.run(h.start())
        line = h.line(key)
        rng = random.Random(3)
        for _ in range(200):
            line.from_device(rng.randbytes(1500))
        assert env.run(h.write_anchors()) == 1
        # a head that did not move is not written again: no line, no audit record
        assert env.run(h.write_anchors()) == 0
        assert read_anchors(path) == {key: h.anchor(key)} and h.anchor(key)["key"] == key
        assert len(digests()) == 1 and "anchors.log" in digests()[0], digests()
        with open(path, encoding="utf-8") as fh:
            got = anchors_log(fh.read(), parse_anchors_digest(digests()[0]))
        assert not got["problem"] and got["heads"] == {key: h.anchor(key)}, got
        assert not [r for r in env.state.read_audit() if r["action"] == "history_anchor"]
        assert env.run(h.verify(key))["anchor"] == "matched"
        assert {i["key"]: i for i in env.run(h.lines())}[key]["anchor"] == h.anchor(key)
        fresh = env.run(h.chain_head(key))
        assert fresh["seq"] >= h.anchor(key)["seq"] and fresh["records"] >= 200
        line.from_device(b"one more")
        env.run(h.close())   # the last chain head, at shutdown (it moved)
        with open(path, encoding="utf-8") as fh:
            assert len(fh.read().splitlines()) == 2
        assert len(digests()) == 2
        final = h.anchor(key)
        h._anchors.clear()
        env.run(h.start())   # read back from anchors.log, which matches the audit log
        assert h.anchor(key) == final and h.anchors_problem == ""
        env.run(h.close())
        assert env.run(h.chain_head(key)) is None
        assert env.run(h.verify(key))["anchor"] == "matched"
        segs = list_segments(os.path.join(h.folder, key))
        assert len(segs) >= 2, segs
        os.remove(segs[-1][1])   # (the newest segment, while ser2netweb is stopped)
        v = env.run(h.verify(key))
        assert not v["ok"] and "removed" in v["problem"], v
        # every file of the line removed: broken too (not "empty")
        for name in os.listdir(os.path.join(h.folder, key)):
            os.remove(os.path.join(h.folder, key, name))
        v = env.run(h.verify(key))
        assert not v["ok"] and v["status"] == "broken" and "gone" in v["problem"], v
    finally:
        env.close()
    print("chain heads: in anchors.log on request (only those that moved) and at close, one "
          "audit record of its chain; read back at start; the newest segment or all files "
          "removed while stopped: found  OK")


def test_anchors_log_written_again():
    env = Env({"mappings": [mapping(A, "PLC-1", free_port())]})
    h, key = env.state.history, mapping_key(A)
    path = os.path.join(h.folder, "anchors.log")
    real = manager_module.ANCHORS_MAX
    manager_module.ANCHORS_MAX = 600
    try:
        env.run(h.start())
        for i in range(8):
            h.line(key).from_device(b"x %d" % i)
            assert env.run(h.write_anchors()) == 1
        with open(path, "rb") as fh:
            data = fh.read()
        assert len(data) <= 600 and read_anchors(path) == {key: h.anchor(key)}
        last = [r["detail"] for r in env.state.read_audit() if r["action"] == "history_anchors"][0]
        rows = data.decode().rstrip("\n").split("\n")
        assert parse_anchors_digest(last) == (len(rows), line_hash(rows[-1])), (last, rows)
        env.run(h.close())
        # a stop between the audit record of a rewrite and its rename: the start finishes it
        extra = "m-zz000000009 seq=1 size=80 records=1 chain=" + "0" * 64 + " ts=1"
        body, end = chained_lines([anchor_text(h.anchor(key)), extra])
        new = body.encode()
        with open(path + ".new", "wb") as fh:
            fh.write(new)
        env.state.audit("local", "history_anchors", f"a rewrite: {anchors_digest_text(2, end)}")
        h._anchors.clear()
        env.run(h.start())
        assert h.anchors_problem == "", h.anchors_problem
        with open(path, "rb") as fh:
            assert fh.read() == new
        assert not os.path.exists(path + ".new") and h.anchor("m-zz000000009") is not None
    finally:
        manager_module.ANCHORS_MAX = real
        env.close()
    print("anchors.log past its size is written again with the newest heads (recorded first); "
          "a start finishes a rewrite a stop cut short  OK")


def test_anchors_log_tamper_evident():
    """anchors.log is a hash chain whose last line the audit log names: lines appended after
    the newest record (a forged reset or head hiding a removal) are not used, an edit while
    running is not blessed by the next record, a file the audit log has no record of is
    said."""
    a, b = mapping_key(A), mapping_key(B)
    env = Env({"mappings": [mapping(A, "PLC-1", free_port()), mapping(B, "Scale", free_port())],
               "history": {"lines": {a: {"mb": 1}, b: {"mb": 1}}}})
    h = env.state.history
    path = os.path.join(h.folder, "anchors.log")

    def append_chained(text: str) -> None:
        with open(path, encoding="utf-8") as fh:
            last = fh.read().rstrip("\n").rsplit("\n", 1)[-1]
        body, _ = chained_lines([text], line_hash(last))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(body)

    def restart() -> None:
        h._anchors.clear()
        env.run(h.start())

    try:
        env.run(h.start())
        rng = random.Random(5)
        for _ in range(300):
            h.line(a).from_device(rng.randbytes(1500))
            h.line(b).from_device(rng.randbytes(1500))
        assert env.run(h.write_anchors()) == 2
        digest = parse_anchors_digest([r["detail"] for r in env.state.read_audit()
                                       if r["action"] == "history_anchors"][0])
        with open(path, encoding="utf-8") as fh:
            got = anchors_log(fh.read(), digest)
        assert not got["problem"] and set(got["heads"]) == {a, b} and got["lines"] == 2, got
        env.run(h.close())
        # 1. while stopped: A's newest segment removed and a reset for A appended (chained)
        segs_a = list_segments(os.path.join(h.folder, a))
        assert len(segs_a) >= 2, segs_a
        os.remove(segs_a[-1][1])
        append_chained(reset_text(a, time.time_ns()))
        restart()
        assert h.anchors_problem == "" and h.anchor(a) is not None
        v = env.run(h.verify(a))
        assert not v["ok"] and v["broken_at"] == segs_a[-1][0], v   # (the reset not used)
        assert v["anchors_log"] == "unconfirmed", v
        env.run(h.close())
        # 2. while stopped: B's newest segment removed and a head of what is left appended
        segs_b = list_segments(os.path.join(h.folder, b))
        os.remove(segs_b[-1][1])
        with HistoryReader(os.path.join(h.folder, b)) as r:
            newest = r.segments()[-1]
        forged = {"key": b, "seq": newest.seq, "size": newest.body_end, "records": 1,
                  "chain": newest.footer.chain.hex(), "ts": time.time_ns()}
        append_chained(anchor_text(forged))
        restart()
        v = env.run(h.verify(b))
        assert not v["ok"] and v["anchor"] != "matched" and v["broken_at"] == segs_b[-1][0], v
        env.run(h.close())
        # 3. while running: a reset for B put in by hand, then an hourly record for A: the
        # change is said (an audit record), never blessed; B keeps its head
        restart()
        head_b = h.anchor(b)
        append_chained(reset_text(b, time.time_ns()))
        h.line(a).from_device(b"moved")
        assert env.run(h.write_anchors()) == 1
        assert "changed while ser2netweb ran" in h.anchors_problem, h.anchors_problem
        assert h.anchor(b) == head_b
        changed = [r for r in env.state.read_audit() if r["action"] == "history_anchors_changed"]
        assert changed and "changed while" in changed[0]["detail"], changed
        env.run(h.close())
        restart()
        assert h.anchor(b) == head_b, "the edit was not blessed by the next record"
        env.run(h.close())
        # 4. no record of anchors.log in the audit log (rotated out, replaced): said
        audit = env.state.audit_path
        with open(audit, encoding="utf-8") as fh:
            rows = [r for r in fh.read().split("\n") if "\thistory_anchors\t" not in r]
        with open(audit, "w", encoding="utf-8") as fh:
            fh.write("\n".join(rows))
        restart()
        assert "no record of anchors.log" in h.anchors_problem, h.anchors_problem
        assert env.run(h.verify(a))["anchors_log"] == "changed"
    finally:
        env.close()
    print("anchors.log: lines appended while stopped (a forged reset, a forged head) are not "
          "used, the removal is found; an edit while running is said, never blessed; no record "
          "of it in the audit log is said  OK")


def test_manager_edges():
    """N9: a fresh reader of a busy line takes the open segment's session index from its
    store (it decodes no block for it); N12: anchors.log that can't be read at start is
    said; N14: a delete whose reset can't be written deletes nothing (the head stays)."""
    env = Env({"mappings": [mapping(A, "PLC-1", free_port()), mapping(B, "Scale", free_port())]})
    h, key = env.state.history, mapping_key(A)
    try:
        env.run(h.start())
        line = h.line(key)
        sid = line.open_session("raw", "10.0.0.1:1")
        rng = random.Random(9)
        for i in range(60):
            for _ in range(20):
                line.to_device(sid, rng.randbytes(200))
            h.store(key).flush().result(60)
        r = h.reader(key)
        decoded = []
        real_raw = r._raw
        r._raw = lambda info, ref: decoded.append(ref) or real_raw(info, ref)
        infos = r.segments()
        assert len(infos[-1].blocks) > 20 and not infos[-1].closed, len(infos[-1].blocks)
        page = r.sessions()
        assert [s["sid"] for s in page["sessions"]] == [sid] and page["sessions"][0]["open"]
        assert len(decoded) <= 2, len(decoded)   # (the SNAPSHOT's and the open record's)
        # N12: anchors.log can't be read at start: said, never silently left out
        env.run(h.close())
        real = h._read_anchors
        h._read_anchors = lambda: (_ for _ in ()).throw(PermissionError(13, "in use"))
        env.run(h.start())
        assert "can't be read" in h.anchors_problem, h.anchors_problem
        h._read_anchors = real
        env.run(h.close())
        h.anchors_problem = ""
        env.run(h.start())
        # N14: the reset first; when it can't be written, nothing is deleted
        b = mapping_key(B)
        h.line(b).from_device(b"some")
        assert env.run(h.write_anchors()) >= 1
        head_b = h.anchor(b)
        env.run(h.set_line(b, {"off": True}))

        def no_reset(_key, _why):
            raise OSError(28, "No space left on device")

        h._anchor_reset = no_reset
        try:
            env.run(h.delete(b))
        except OSError:
            pass
        else:
            raise AssertionError("deleted without its reset")
        assert os.path.isdir(os.path.join(h.folder, b)) and h.anchor(b) == head_b
    finally:
        env.close()
    print("a fresh reader takes the open segment's session index from the store; anchors.log "
          "unreadable at start is said; a delete whose reset can't be written deletes "
          "nothing  OK")


def test_delete_resets_the_chain_head():
    # fixed port: the mapping is disabled, nothing listens
    env = Env({"mappings": [mapping(A, "PLC-1", 24141)]})
    h, key = env.state.history, mapping_key(A)
    try:
        env.run(h.start())
        cleared: list = []
        h.on_clear.append(lambda k, why: cleared.append((k, why)))
        for i in range(300):
            h.line(key).from_device(b"before %d " % i + bytes(200))
        assert env.run(h.write_anchors()) == 1
        old = h.anchor(key)
        assert env.run(h.delete(key, user="admin")) == "cleared"
        env.run(h.set_line(key, {"off": True}, user="admin"))
        assert env.run(h.delete(key, user="admin")) == "deleted"
        assert cleared == [(key, "cleared"), (key, "deleted")], cleared
        assert h.anchor(key) is None and key not in read_anchors(
            os.path.join(h.folder, "anchors.log"))
        env.run(h.close())
        h._anchors.clear()
        env.run(h.start())   # (a restart: the old head is not read back)
        assert h.anchor(key) is None and h.anchors_problem == ""
        h.line(key).settle = lambda: h.line(key).from_device(b"collected")
        env.run(h.set_line(key, {}, user="admin"))   # on again: a new folder, same key
        h.line(key).from_device(b"after")
        v = env.run(h.verify(key))   # (settles first: "collected" is in it)
        assert v["ok"] and v["anchor"] is None, v
        first = env.events(key, types=list(R.NAMES.values()))
        assert [e.name for e in first[:2]] == ["snapshot", "line_event"], first[:3]
        assert first[1].attrs["what"] == "history-on", first[1].attrs   # (its first record)
        assert [e.data for e in first if e.is_data] == [b"after", b"collected"], first
        with HistoryReader(os.path.join(h.folder, key)) as r:
            assert r.verify(old)["status"] == "broken"   # (what the reset spares it)
    finally:
        env.close()
    print("deleting a line's history resets its chain head (anchors.log): a folder made again "
          "is not checked against the old one, also after a restart  OK")


def test_delete_that_fails_deletes_nothing():
    """A history whose files can't be deleted now (Windows: a download has one open) is as
    it was; what a deletion cut short left is removed at the next start."""
    env = Env({"mappings": [mapping(A, "PLC-1", free_port())]})
    h, key = env.state.history, mapping_key(A)
    folder = os.path.join(h.folder, key)
    real_rename, real_unlink = os.rename, os.unlink
    try:
        env.run(h.start())
        for i in range(300):
            h.line(key).from_device(b"before %d " % i + bytes(200))
        assert env.run(h.write_anchors()) == 1
        env.run(h.set_line(key, {"off": True}, user="admin"))
        before, head = sorted(os.listdir(folder)), h.anchor(key)
        assert head is not None and len(before) >= 2, (before, head)

        def in_use(src, dst, **kw):   # (as Windows for a folder with an open file in it)
            raise PermissionError(13, "in use", str(src))

        def unlink_in_use(path, *a, **kw):
            if str(path).endswith(".s2h"):
                raise PermissionError(13, "in use", str(path))
            return real_unlink(path, *a, **kw)

        os.rename, os.unlink = in_use, unlink_in_use
        try:
            env.run(h.delete(key, user="admin"))
        except OSError:
            pass
        else:
            raise AssertionError("deleted although a file was in use")
        finally:
            os.rename, os.unlink = real_rename, real_unlink
        assert sorted(os.listdir(folder)) == before, sorted(os.listdir(folder))
        assert h.anchor(key) == head, h.anchor(key)
        assert env.run(h.verify(key))["ok"]
        # the folder gets its other name, but no file of it can be deleted (none: which one
        # is tried first is the file system's order)
        def unlink_none(path, *a, **kw):
            raise PermissionError(13, "in use", str(path))

        os.unlink = unlink_none
        try:
            env.run(h.delete(key, user="admin"))
        except OSError:
            pass
        else:
            raise AssertionError("deleted although no file could be")
        finally:
            os.unlink = real_unlink
        assert sorted(os.listdir(folder)) == before, sorted(os.listdir(folder))
        assert h.anchor(key) == head, h.anchor(key)
        saved = read_anchors(os.path.join(h.folder, "anchors.log"))[key]
        assert (saved["seq"], saved["chain"]) == (head["seq"], head["chain"]), saved
        v = env.run(h.verify(key))
        assert v["ok"] and "anchors_log" not in v, v
        # a stop right after the folder got its other name
        env.run(h.close())
        left = os.path.join(h.folder, manager_module.DELETED + key + "-0123abcd")
        os.rename(folder, left)
        h._anchors.clear()
        env.run(h.start())
        assert not os.path.exists(left) and h.anchor(key) is None, os.listdir(h.folder)
    finally:
        env.close()
    print("a history that can't be deleted now is as it was, its chain head too; a deletion "
          "cut short is finished at the next start  OK")


def test_readers_are_bounded():
    env = Env({"mappings": [mapping(A, "PLC-1", 24151)]})
    h = env.state.history
    try:
        keys = [mapping_key(f"a{n:011d}") for n in range(READERS_MAX + 3)]
        for k in keys:
            h.reader(k)
        assert list(h._readers) == keys[-READERS_MAX:], list(h._readers)
        h.reader(keys[-READERS_MAX])   # (used: the newest now)
        assert list(h._readers)[-1] == keys[-READERS_MAX]
        for r in h._readers.values():
            r.used_at -= 10 ** 6
        h.reader(keys[-1])
        h._let_readers_go()
        assert list(h._readers) == [keys[-1]], list(h._readers)
        # a key whose "folder" is a file: no zip opened on the event loop, no exception
        os.makedirs(h.folder, exist_ok=True)
        with open(os.path.join(h.folder, mapping_key(B)), "wb") as fh:
            fh.write(b"PK\x03\x04 not a zip")
        r = h.reader(mapping_key(B))
        assert r.verify()["status"] in ("empty", "broken")
    finally:
        env.close()
    print("the manager keeps readers for the lines read last and lets idle ones go; a reader "
          "is made without looking at a file  OK")


def test_close_in_time_and_opens_after_close():
    env = Env({"mappings": [mapping(A, "PLC-1", free_port())]})
    h, key = env.state.history, mapping_key(A)
    try:
        env.run(h.start())
        st = h.store(key)
        entered, gate = threading.Event(), threading.Event()
        st._job(lambda: (entered.set(), gate.wait(10)))   # (a writer that is slow)
        assert entered.wait(10)
        for i in range(50):
            h.line(key).from_device(b"late %d" % i + bytes(1000))
        threading.Timer(0.6, gate.set).start()   # (past its time for traffic: 0.2 s)
        t0 = time.monotonic()
        env.run(h.close(timeout=1.2))
        assert time.monotonic() - t0 < 5
        evs = env.events(key, types=list(R.NAMES.values()))
        gaps = [plain(e.attrs) for e in evs if e.type == R.GAP]
        assert gaps and gaps[-1]["why"] == "shutdown" and gaps[-1]["bytes"] > 0, gaps
        v = env.run(h.verify(key))
        assert v["ok"] and not v["open"], v   # (closed with its footer)
        # the pool refuses stores once the manager closed it (one opened as it shut down)
        try:
            HistoryStore(os.path.join(h.folder, key), key, limit=MB, pool=h.pool)
        except RuntimeError:
            pass
        else:
            raise AssertionError("a store registered with a closed pool")
        env.run(h.start())
        assert h.store(key) is not None
    finally:
        env.close()
    print("close: traffic still queued when its time is nearly up is counted (GAP shutdown), "
          "the segment is closed with its footer; a closed pool takes no store  OK")


def test_engine_starts_and_stops_it():
    # fixed port: the mapping is disabled, nothing listens
    env = Env({"mappings": [mapping(A, "PLC-1", 24121)], "updates": {"mode": "off"}})
    st = env.state
    try:
        order: list[str] = []

        def recorded(name, fn):
            async def call(*args, **kw):
                order.append(name)
                return await fn(*args, **kw)
            return call

        st.supervisor.start_all = recorded("mappings start", st.supervisor.start_all)
        st.supervisor.stop_all = recorded("mappings stop", st.supervisor.stop_all)
        st.can.stop_all = recorded("can stop", st.can.stop_all)
        st.history.start = recorded("history start", st.history.start)
        st.history.close = recorded("history close", st.history.close)
        env.run(st.start_engine())
        assert st.history.store(mapping_key(A)) is not None
        env.run(st.stop_engine())
        assert st.history.store(mapping_key(A)) is None
        assert order == ["history start", "mappings start", "can stop", "mappings stop",
                         "history close"], order
        evs = env.events(mapping_key(A), types=["snapshot"])
        assert evs and evs[0].type == R.SNAPSHOT and evs[0].attrs["label"] == "PLC-1"
        assert evs[0].attrs["settings"]["serial"]["port"] == f"/dev/s2n-hist-{A}"
    finally:
        env.close()
    print("the engine opens the stores before the mappings start and closes them after the "
          "mappings and CAN buses stopped  OK")


if __name__ == "__main__":
    test_settings_section()
    test_older_release_drops_it()
    test_lines_follow_the_configuration()
    test_settings_changes()
    test_backup_restore_keeps_the_history_settings()
    test_chain_heads()
    test_anchors_log_written_again()
    test_anchors_log_tamper_evident()
    test_manager_edges()
    test_delete_resets_the_chain_head()
    test_delete_that_fails_deletes_nothing()
    test_readers_are_bounded()
    test_close_in_time_and_opens_after_close()
    test_engine_starts_and_stops_it()
    print("\nPASS: the traffic history of every line and its settings")
