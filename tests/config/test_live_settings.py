"""Live and default settings of mappings and CAN buses (issue #175, ser2netweb/live.py).

A change of a mapping or a CAN bus is live: it changes what runs, not config.json, until it
is saved as default; a restart runs the defaults again. Checks:
  * an edit of the mappings writes nothing (ConfigEdit.saved False, .live True), and the
    live changes are told per id (changed, added, removed; start / stop count, a timed
    capture's end doesn't); config.json keeps the defaults while another section's edit
    is written (the disk view);
  * save_default writes only the ids asked for (an added one at its live position, a
    deletion with its files deleted then); a live delete keeps the files and a revert of
    it finds them; revert puts the default back and its runner runs it again; a revert of
    a live-only mapping deletes its files; the audit records; unknown ids change nothing;
  * a clash on save_default (A takes B's saved port) or on revert (A goes back to a port
    live B took) is refused naming the other mapping, and changes nothing;
  * a restart (a new AppState from config.json) drops the live changes; the shutdown's
    log line and audit record name them; an update's install lists them as what it drops
    (not for the mode auto), and its self-check expects only what has no live change to
    run again as now;
  * the account expiry, a --set-password request and the renewal of an old password hash
    at sign-in write config.json with the defaults, never a live change;
  * a timed capture's end is kept in the default too and survives a restart;
  * a reload of config.json and a backup restore set the defaults: what has no live change
    follows them, a live change stays; a reload whose new defaults clash with a live change
    kept is refused, naming it;
  * an import is live, the port pools it brings are written; an older config.json loads
    with live == saved;
  * CAN: the adapter settings set on a running bus go into the live bus without a restart
    of its hub, save_default keeps them, revert starts the hub afresh with the saved ones;
    a live delete keeps <data>/can/<id>/;
  * what start-up accepted while broken stays accepted for the layer that still has it
    after a reload or a restore (a clash the file fixed while a live change keeps it);
  * save_default, revert and the port pools are held to the edit rules in the layer they
    go into (a pool or the admin UI's port on a mapping's saved port), Copy keeps clear of
    the defaults, and a reload of an untouched file compares it with the defaults;
  * a mapping or CAN bus made live and deleted, or deleted live and dropped by new
    defaults, goes with its files at once; a CAN database file stays while the default
    attaches it and goes once neither layer does;
  * mappings and buses without an id in config.json get theirs written at start;
  * a save_default whose write fails changes nothing; a backup restore's new defaults are
    what the runners run;
  * no code writes config.json from the live configuration (ConfigStore.save of
    state.config): every write goes through AppState.write_config.

Run: python3 tests/config/test_live_settings.py
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App
from tests._server import free_port
from tests.web.test_login_throttle import CSRF, call, login

from ser2netweb import importer, live
from ser2netweb.config import AppConfig, ConfigError, ConfigStore, MappingConfig
from ser2netweb.reload import reload_config
from ser2netweb.state import AppState
from ser2netweb.web import auth
from ser2netweb.web.routes import ops
from ser2netweb.web.server import build_app

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
PW = "live-settings-pass-1"
A, B, C, D = "a00000000001", "b00000000001", "c00000000001", "d00000000001"
F, G = "f00000000001", "e00000000001"


def mapping(mid: str, name: str, port: int, enabled: bool = False, **extra) -> dict:
    return {"id": mid, "name": name, "enabled": enabled,
            "serial": {"port": f"/dev/s2n-live-{mid}"},
            "network": {"mode": "server", "bind_ip": "127.0.0.1", "port": port}, **extra}


def admin() -> dict:
    return {"username": "admin", "password_hash": auth.hash_password(PW), "role": "admin",
            "pwd_version": 1}


def make_state(d: str, **config) -> AppState:
    store = ConfigStore(os.path.join(d, "config.json"))
    cfg = AppConfig.from_dict({"users": [admin()], **config})
    store.save(cfg)
    return AppState(store, cfg)


def on_disk(state: AppState) -> dict:
    with open(state.store.path, encoding="utf-8") as fh:
        return json.load(fh)


def raw(state: AppState) -> str:
    with open(state.store.path, encoding="utf-8") as fh:
        return fh.read()


def names(d: dict) -> list[str]:
    return [m["name"] for m in d["mappings"]]


def audit(state: AppState) -> list[list[str]]:
    try:
        with open(state.audit_path, encoding="utf-8") as fh:
            return [ln.split("\t") for ln in fh.read().split("\n") if ln]
    except FileNotFoundError:
        return []


def touch(path: str) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("x\n")
    return path


def run(coro_fn) -> None:
    d = tempfile.mkdtemp(prefix="s2n-live-")
    try:
        asyncio.run(coro_fn(d))
    finally:
        from tests._asgi import _close_loggers
        _close_loggers()
        shutil.rmtree(d, ignore_errors=True)


async def replace(state: AppState, mid: str, **changes) -> MappingConfig:
    """A live edit of a mapping, as the form or the REST API makes it (a new object)."""
    async with state.edit_config() as edit:
        old = state.config.get_mapping(mid)
        m = copy.deepcopy(old)
        for key, value in changes.items():
            target, _, attr = key.rpartition("__")
            setattr(getattr(m, target) if target else m, attr, value)
        state.config.mappings[state.config.mappings.index(old)] = m
    assert edit.live and not edit.saved, "a mapping edit is live and writes nothing"
    return m


# ---------------------------------------------------------------- edits are live
async def _edits(d: str) -> None:
    pa, pb = free_port(), free_port()
    state = make_state(d, mappings=[mapping(A, "alpha", pa), mapping(B, "beta", pb)])
    before, backups = raw(state), state.store.backup_names()
    assert not state.live_changes() and state.live_changes().count == 0
    await replace(state, A, name="alpha-live")
    async with state.edit_config() as edit:
        state.config.mappings.append(MappingConfig.from_dict(mapping(C, "gamma", free_port())))
        state.config.mappings.remove(state.config.get_mapping(B))
    assert edit.live and not edit.saved
    assert raw(state) == before and state.store.backup_names() == backups, \
        "config.json is not written for a live change"
    changes = state.live_changes()
    assert changes.mappings == {A: "changed", C: "added", B: "removed"}, changes
    assert changes.to_json() == {"count": 3, "can_buses": [], "mappings": [
        {"id": A, "name": "alpha-live", "change": "changed"},
        {"id": C, "name": "gamma", "change": "added"},
        {"id": B, "name": "beta", "change": "removed"}]}, changes.to_json()
    assert live.mapping_change(state, A) == "changed" and live.mapping_change(state, D) is None
    assert live.saved_mapping(state, C) is None and live.saved_mapping(state, B).name == "beta"
    assert live.saved_mapping(state, A) is not state.config.get_mapping(A), "deep copies"
    print("edit: a mapping change is live (config.json untouched), told as changed / added / "
          "removed  OK")

    # another section's change is written, with the defaults of the mappings
    async with state.edit_config() as edit:
        state.config.trace_max_age_days = 7
    assert edit.saved and not edit.live
    disk = on_disk(state)
    assert disk["trace_max_age_days"] == 7 and names(disk) == ["alpha", "beta"], disk["mappings"]
    assert state.live_changes().count == 3
    print("edit: another section's change is written with the default mappings, the live "
          "ones stay live  OK")

    # start / stop are live changes; a capture's end time is not one
    async with state.edit_config():
        state.config.get_mapping(A).enabled = True
    assert live.mapping_change(state, A) == "changed"
    await live.revert(state, mappings=[A])
    assert not live.mapping_change(state, A)
    async with state.edit_config():
        state.config.get_mapping(A).options.trace_until = time.time() + 600
    assert not live.mapping_change(state, A), "trace_until is no setting"
    print("edit: a start or stop is a live change, a capture's end time is not  OK")


def test_edits() -> None:
    run(_edits)


# ---------------------------------------------------------------- save as default, revert
async def _save_and_revert(d: str) -> None:
    pa, pb, pc = free_port(), free_port(), free_port()
    state = make_state(d, mappings=[mapping(A, "alpha", pa, enabled=True),
                                    mapping(B, "beta", pb)])
    await state.supervisor.start_all(state.config)
    try:
        await replace(state, A, name="alpha-live")
        await replace(state, B, name="beta-live")
        out = await live.save_default(state, mappings=[A], can_buses=(), ip="10.0.0.9",
                                      user="admin")
        assert out.saved and out.to_json() == {"saved": True, "can_buses": [], "mappings": [
            {"id": A, "name": "alpha-live", "change": "changed"}]}, out.to_json()
        assert names(on_disk(state)) == ["alpha-live", "beta"], "only that id is written"
        assert state.live_changes().mappings == {B: "changed"}
        rec = audit(state)[-1]
        assert rec[1:] == ["10.0.0.9", "mapping_save_default", "alpha-live (changed)", "admin"]
        print("save_default: only the id asked for is written, with an audit record  OK")

        # an added mapping goes in at its live position
        async with state.edit_config():
            state.config.mappings.insert(1, MappingConfig.from_dict(mapping(C, "gamma", pc)))
        out = await live.save_default(state, mappings=C)
        assert names(on_disk(state)) == ["alpha-live", "gamma", "beta"]
        # unknown ids: nothing changes
        before = raw(state)
        for kw in ({"mappings": [B, "nosuchid0001"]}, {"can_buses": ["nosuchbus001"]}):
            try:
                await live.save_default(state, **kw)
            except live.UnknownIds as e:
                assert "nosuch" in str(e)
            else:
                raise AssertionError(f"unknown ids accepted: {kw}")
        assert raw(state) == before and state.live_changes().mappings == {B: "changed"}
        print("save_default: an added mapping goes in at its live position; unknown ids "
              "change nothing  OK")

        # a live delete keeps the files; revert finds them; save of the delete removes them
        files = [touch(state.mapping_log_path(C)),
                 touch(os.path.join(state.traces_dir, f"{C}-gamma.log"))]
        assert await ops.delete_mapping(state, C) is not None
        assert all(os.path.exists(f) for f in files), "a live delete keeps the files"
        assert live.mapping_change(state, C) == "removed"
        await live.revert(state, mappings=[C])
        assert [m.id for m in state.config.mappings] == [A, C, B], "back at its saved place"
        assert all(os.path.exists(f) for f in files)
        await ops.delete_mapping(state, C)
        out = await live.save_default(state, mappings=[C], api=True, user="robot")
        assert out.mappings[0].change == "removed" and C not in str(on_disk(state)["mappings"])
        assert not any(os.path.exists(f) for f in files), "saved delete: files deleted"
        assert audit(state)[-1][2:] == ["api_mapping_save_default", "gamma (removed)", "robot"]
        print("delete: live keeps the logs and traces (a revert finds them); saved as default "
              "deletes them  OK")

        # revert: the default comes back, and its runner runs it
        p_live = free_port()
        m = await replace(state, A, network__port=p_live)
        await state.supervisor.apply_mapping(m)
        assert state.supervisor.get_runner(A).mapping.network.port == p_live
        out = await live.revert(state, mappings=[A])
        assert out.mappings[0].change == "changed" and not live.mapping_change(state, A)
        assert state.config.get_mapping(A).network.port == pa
        assert state.supervisor.get_runner(A).mapping.network.port == pa, "runner follows"
        assert audit(state)[-1][2] == "mapping_revert"
        # a live-only mapping reverted is gone for good, with its files
        async with state.edit_config():
            state.config.mappings.append(MappingConfig.from_dict(mapping(D, "delta", pc)))
        log = touch(state.mapping_log_path(D))
        await live.revert(state, mappings=[D])
        assert state.config.get_mapping(D) is None and not os.path.exists(log)
        print("revert: the default comes back and its runner runs it; a live-only mapping "
              "goes with its files  OK")

        # all at once
        await replace(state, A, name="x")
        async with state.edit_config():
            state.config.mappings.append(MappingConfig.from_dict(mapping(D, "delta", pc)))
        assert state.live_changes().count == 3   # (B is still changed)
        out = await live.revert(state)   # (the defaults: () = none)
        assert state.live_changes().count == 3 and not out.done and not out.changed
        out = await live.revert(state, None, None)   # (None, passed: every one)
        assert not state.live_changes() and len(out.changed) == 3
        rec = audit(state)[-1]
        assert rec[2] == "live_revert_all" and rec[3].startswith("3: "), rec
        await replace(state, B, name="beta-2")
        out = await live.save_default(state, None, None)
        assert names(on_disk(state)) == ["alpha-live", "beta-2"]
        assert audit(state)[-1][2] == "live_save_all"
        out = await live.save_default(state, None, None)
        assert not out.saved and not out.changed, "nothing to save: nothing written"
        print("save_default / revert: () (the default) takes none, None every one (one "
              "audit record each); nothing to do writes nothing  OK")
    finally:
        await state.supervisor.stop_all()


def test_save_and_revert() -> None:
    run(_save_and_revert)


# ---------------------------------------------------------------- clashes
async def _clashes(d: str) -> None:
    p1, p2, p3, p4 = free_port(), free_port(), free_port(), free_port()
    state = make_state(d, mappings=[mapping(A, "alpha", p1), mapping(B, "beta", p2)])
    # live: B moves away, A takes B's port; saving A alone clashes with B's default
    await replace(state, B, network__port=p3)
    await replace(state, A, network__port=p2)
    before, saved = raw(state), [m.to_dict() for m in state.saved.mappings]
    try:
        await live.save_default(state, mappings=[A])
    except ConfigError as e:
        text = str(e)
        assert "mapping 'beta'" in text and "Save mapping 'beta' as default too, or save all " \
            "live changes as default." in text, text
        assert f"port {p2}" in text, text
    else:
        raise AssertionError("a save that clashes with another default was accepted")
    assert raw(state) == before and [m.to_dict() for m in state.saved.mappings] == saved
    await live.save_default(state, mappings=[A, B])
    assert [m["network"]["port"] for m in on_disk(state)["mappings"]] == [p2, p3]
    print("clash: save_default of one mapping that takes another's saved port is refused, "
          "naming it; nothing changes; both together are saved  OK")

    # live: A moves away, B takes A's old port; reverting A alone clashes with live B
    await replace(state, A, network__port=p4)
    await replace(state, B, network__port=p2)
    live_before = [m.to_dict() for m in state.config.mappings]
    try:
        await live.revert(state, mappings=[A])
    except ConfigError as e:
        assert "Put mapping 'beta' back to default too, or put all live changes back to " \
            "default." in str(e), str(e)
    else:
        raise AssertionError("a revert that clashes with a live mapping was accepted")
    assert [m.to_dict() for m in state.config.mappings] == live_before
    await live.revert(state, None, None)
    assert not state.live_changes()
    print("clash: a revert onto a port a live mapping took is refused, naming it; nothing "
          "changes; revert of all works  OK")


def test_clashes() -> None:
    run(_clashes)


# ---------------------------------------------------------------- restart, shutdown
async def _restart(d: str) -> None:
    state = make_state(d, mappings=[mapping(A, "alpha", free_port())])
    await replace(state, A, name="alpha-live")
    async with state.edit_config():
        state.config.mappings.append(MappingConfig.from_dict(mapping(B, "beta", free_port())))
    assert live.note_dropped(state) == 2
    rec = audit(state)[-1]
    assert rec[2] == "live_changes_dropped" and rec[3] == (
        "2: mapping 'alpha-live' (changed), mapping 'beta' (added)"), rec
    with open(state.log_path, encoding="utf-8") as fh:
        assert "WARNING: shutting down with 2 live change(s) not saved as default" in fh.read()
    again = AppState(state.store, state.store.load())
    assert [m.name for m in again.config.mappings] == ["alpha"] and not again.live_changes()
    n = len(audit(again))
    assert live.note_dropped(again) == 0 and len(audit(again)) == n
    print("restart: the live changes are dropped (named in the log and the audit log at "
          "shutdown); live == saved at start  OK")


def test_restart() -> None:
    run(_restart)


# ---------------------------------------------------------------- updates
async def _updates(d: str) -> None:
    from ser2netweb.updates import guards, selfcheck
    state = make_state(d, mappings=[mapping(A, "alpha", free_port()),
                                    mapping(B, "beta", free_port())])
    assert guards.busy(state) == [] and guards.live_count(state) == 0
    await replace(state, A, name="alpha-live")
    assert guards.busy(state) == ["1 live change is not saved as default and will be lost."]
    assert guards.busy(state, live=False) == [], "the mode auto is not held up by them"
    async with state.edit_config():
        state.config.mappings.append(MappingConfig.from_dict(mapping(C, "gamma", free_port())))
    assert guards.live_changes_text(state) == \
        "2 live changes are not saved as default and will be lost."
    state.supervisor.all_status = lambda: {i: {"state": "running"} for i in (A, B, C)}
    assert selfcheck.snapshot(state)["mappings"] == [B], \
        "after an update's restart, only what has no live change is expected to run as now"
    print("updates: the live changes are listed as what an install drops (not for the mode "
          "auto); the self-check expects only mappings without a live change  OK")


def test_updates() -> None:
    run(_updates)
    # an admin's install needs force; the mode auto installs in its window all the same
    import types

    from tests._fake_github import FakeGitHub
    from tests.updates.test_update_auto import (INSIDE, PATCH, Fake, auto, checker, found, installer,
                                  make_state as update_state, refused)
    with tempfile.TemporaryDirectory() as tmp, FakeGitHub() as gh:
        gh.publish(PATCH)

        async def scenario():
            st = update_state(tmp)
            st.live_changes = lambda: types.SimpleNamespace(
                count=2, mappings={A: "changed", B: "added"}, can_buses={})
            fake = Fake()
            with installer(fake):
                c = checker(st, gh, INSIDE)
                await found(c)
                await refused("busy", c.install(PATCH, by="admin"),
                              "2 live changes are not saved as default and will be lost.")
                # waiting for something else: the page lists that, not the live changes
                from ser2netweb.web.routes import updates as updates_routes
                st.updates = c
                st.pending_imports = {"t": {"created": time.monotonic(), "user": "op"}}
                view = updates_routes.auto_view(st)
                assert view["state"] == "waiting-busy" and len(view["busy"]) == 1 and \
                    "waits to be confirmed" in view["busy"][0], view["busy"]
                assert view["live"] == "2 live changes are not saved as default and will " \
                    "be lost.", view["live"]
                st.pending_imports = {}
                assert auto(c)["state"] == "install", auto(c)
                await c._auto()
                await c.wait_installing()
                assert len(fake.calls) == 1 and fake.calls[0]["requested_by"] == "auto"
                assert any(f"installing ser2netweb {PATCH} (auto): 2 live change(s) not saved "
                           "as default are dropped by its restart" in x for x in st.lines), \
                    st.lines
                await c.stop()
        asyncio.run(scenario())
    print("updates: an admin's install is refused (busy) for live changes without force; the "
          "mode auto installs and logs how many it drops  OK")


# ---------------------------------------------------------------- other writers
async def _writers(d: str) -> None:
    old = "op-old-pass-1"
    from tests.web.test_password_hashing import legacy_hash
    state = make_state(d, mappings=[mapping(A, "alpha", free_port())], users=[
        admin(),
        {"username": "op", "password_hash": legacy_hash(old), "role": "operator",
         "pwd_version": 3},
        {"username": "ldapuser", "password_hash": "", "role": "viewer", "source": "ldap",
         "pwd_version": 1}],
        external_users_expire_days=30)
    await replace(state, A, name="alpha-live")
    # unused LDAP account removed (hourly)
    state.signins.loaded = True
    state.signins.expired = lambda users, days, now=None: [u for u in users if u.username == "ldapuser"]
    gone = await state.expire_external_accounts()
    assert [u.username for u in gone] == ["ldapuser"]
    disk = on_disk(state)
    assert [u["username"] for u in disk["users"]] == ["admin", "op"]
    assert names(disk) == ["alpha"], "the account expiry wrote a live change"
    # --set-password while running
    ok, _msg = await state._apply_account_request(
        {"action": "set_password", "username": "admin",
         "password_hash": auth.hash_password("new-admin-pass-1")})
    assert ok and names(on_disk(state)) == ["alpha"]
    assert on_disk(state)["users"][0]["password_hash"] == state.config.users[0].password_hash
    # an old password hash renewed at sign-in
    app = build_app(state)
    assert (await login(app, "op", old))[0] == 303
    disk = on_disk(state)
    assert disk["users"][1]["password_hash"].startswith("scrypt:16384:8:5$") and \
        names(disk) == ["alpha"]
    assert state.config.get_mapping(A).name == "alpha-live", "still live"
    print("writers: the account expiry, --set-password and a renewed password hash write the "
          "default mappings, never a live change  OK")


def test_writers() -> None:
    run(_writers)


# ---------------------------------------------------------------- captures
async def _capture(d: str) -> None:
    state = make_state(d, mappings=[mapping(A, "alpha", free_port()),
                                    mapping(B, "beta", free_port())])
    await replace(state, A, name="alpha-live")
    until = await state.captures.begin(A, 600)
    assert state.saved.get_mapping(A).options.trace_until == until
    disk = on_disk(state)
    assert disk["mappings"][0]["options"]["trace_until"] == until and names(disk) == [
        "alpha", "beta"], "the capture's end is written, the live name is not"
    assert state.live_changes().mappings == {A: "changed"}
    again = AppState(state.store, state.store.load())
    assert again.config.get_mapping(A).options.trace_until == until, "survives a restart"
    # save_default and revert keep the capture's end
    await live.revert(state, mappings=[A])
    assert state.config.get_mapping(A).options.trace_until == until
    async with state.edit_config():   # (made live: config.json has no default to keep it)
        state.config.mappings.append(MappingConfig.from_dict(mapping(C, "gamma", free_port())))
    until_c = await state.captures.begin(C, 900)
    assert state.saved.get_mapping(C) is None and "c00000000001" not in raw(state)
    await live.save_default(state, mappings=[C])
    assert state.saved.get_mapping(C).options.trace_until == until_c
    assert on_disk(state)["mappings"][2]["options"]["trace_until"] == until_c
    assert await state.captures.end(C)
    assert await state.captures.end(A)
    assert on_disk(state)["mappings"][0]["options"]["trace_until"] == 0
    assert state.saved.get_mapping(A).options.trace_until == 0
    print("capture: its end is kept in the default too (survives a restart), save_default "
          "and revert keep the live one, and its end clears both  OK")


def test_capture() -> None:
    run(_capture)


# ---------------------------------------------------------------- new defaults
async def _rebase(d: str) -> None:
    pa, pb, pc, pd = free_port(), free_port(), free_port(), free_port()
    state = make_state(d, mappings=[mapping(A, "alpha", pa), mapping(B, "beta", pb),
                                    mapping(C, "gamma", pc)])
    first_backup = state.store.backup_names()[0]
    await replace(state, A, name="alpha-live")
    runner_obj = state.config.get_mapping(C)
    # config.json edited by hand: A and B renamed, C kept, D added
    disk = on_disk(state)
    disk["mappings"][0]["name"] = "alpha-file"
    disk["mappings"][1]["name"] = "beta-file"
    disk["mappings"].append(mapping(D, "delta", pd))
    with open(state.store.path, "w", encoding="utf-8") as fh:
        json.dump(disk, fh)
    ok, text = await reload_config(state, "test")
    assert ok, text
    assert [m.name for m in state.config.mappings] == ["alpha-live", "beta-file", "gamma",
                                                       "delta"]
    assert [m.name for m in state.saved.mappings] == ["alpha-file", "beta-file", "gamma",
                                                      "delta"]
    assert state.config.get_mapping(C) is runner_obj, "an unchanged mapping keeps its object"
    assert state.live_changes().mappings == {A: "changed"}
    print("reload: the file's mappings are the new defaults; a live change stays, the rest "
          "follows  OK")

    # a reload whose defaults clash with a live change kept is refused, naming it
    await replace(state, B, network__port=free_port())
    p_b = state.config.get_mapping(B).network.port
    disk = on_disk(state)
    disk["mappings"][3]["network"]["port"] = p_b   # D takes the port B has live
    with open(state.store.path, "w", encoding="utf-8") as fh:
        json.dump(disk, fh)
    ok, text = await reload_config(state, "test")
    assert not ok and "mapping 'beta-file'" in text and "save it as default or put it back " \
        "to default first" in text, text
    assert state.saved.get_mapping(D).network.port == pd, "nothing changed"
    print("reload: refused when a live change kept clashes with the new defaults, naming "
          "it  OK")
    await state.supervisor.stop_all()

    # a backup restore sets the defaults the same way
    await live.revert(state, None, None)
    await replace(state, B, name="beta-live")
    app = build_app(state)
    user = state.config.get_user("admin")
    cookie = auth.issue_session(state.config.secret_key, 3600, "admin", user.pwd_version)
    st, _h, body = await call(app, "POST", "/settings/backups/restore", {"name": first_backup},
                              headers={"Content-Type": "application/x-www-form-urlencoded",
                                       "Cookie": f"ser2net_csrf={CSRF}; "
                                                 f"ser2net_session={cookie}"})
    assert st in (200, 303), (st, body[-500:])
    assert names(on_disk(state)) == ["alpha", "beta", "gamma"], "the backup's defaults"
    assert [m.name for m in state.config.mappings] == ["alpha", "beta-live", "gamma"]
    assert state.live_changes().mappings == {B: "changed"}
    print("backup restore: its mappings are the new defaults (written); a live change "
          "stays  OK")
    await state.supervisor.stop_all()


def test_rebase() -> None:
    run(_rebase)


# ---------------------------------------------------------------- import
async def _import(d: str) -> None:
    state = make_state(d, mappings=[mapping(A, "alpha", free_port())])
    text = ("connection: &lab\n"
            f"  accepter: tcp,127.0.0.1,{free_port()}\n"
            "  connector: serialdev,/dev/s2n-live-lab,9600n81\n"
            "  enable: off\n"
            "rotator: &r\n"
            f"  accepter: tcp,127.0.0.1,{free_port()}\n"
            "  connections: [ lab ]\n").encode()
    plan = importer.parse_for_preview(text, "ser2net.yaml")
    try:
        _rows, _maps, edit = await ops.import_mappings(state, plan, "merge")
        assert edit.live and edit.saved
        disk = on_disk(state)
        assert [p["name"] for p in disk["pools"]] == ["r"] and names(disk) == ["alpha"]
        changes = state.live_changes()
        assert list(changes.mappings.values()) == ["added"] and \
            list(changes.mapping_names.values()) == ["lab"], changes
        print("import: its mappings are live, the port pool it brings is written  OK")
    finally:
        await state.supervisor.stop_all()


def test_import() -> None:
    run(_import)


# ---------------------------------------------------------------- CAN
BUS = "bus000000001"
ADMIN_T = "s2n_live-settings-admin"


def test_can() -> None:
    cfg = {"users": [admin()],
           "api_tokens": [{"id": "00000000000000c1", "name": "root",
                           "sha256": auth.hash_token(ADMIN_T), "role": "admin",
                           "created": time.time(), "expires": 0}],
           "can_buses": [{"id": BUS, "name": "live", "adapter": {"backend": "sim",
                                                                  "channel": "s2n-live"},
                          "bus": {"bitrate": 125000, "listen_only": True,
                                  "restart_ms": 100}}]}
    bearer = {"Authorization": f"Bearer {ADMIN_T}"}
    with App(cfg) as a:
        st = a.state
        rl = a.loop.run_until_complete
        rl(st.write_config())   # (config.json: the defaults)
        rl(st.can.start_all())
        hub = st.can.hub(BUS)
        assert hub is not None
        # (start_all doesn't wait for the adapter: the hub's reader opens it, and settings
        # are refused until then)
        end = time.monotonic() + 15
        while hub.state != "running":
            assert time.monotonic() < end, hub.snapshot()
            time.sleep(0.01)
        code, _h, body = a.call("PUT", f"/api/v1/can/buses/{BUS}/settings",
                                json_body={"bitrate": 250000}, headers=bearer)
        assert code == 200 and json.loads(body)["settings"]["ok"], body
        assert st.can.hub(BUS) is hub, "the settings are taken live: no restart"
        assert st.config.get_can_bus(BUS).bus.bitrate == 250000
        assert on_disk(st)["can_buses"][0]["bus"]["bitrate"] == 125000
        assert live.can_bus_change(st, BUS) == "changed"
        # another live change of the bus is handed to its hub, still without a restart
        code, _h, body = a.call("PATCH", f"/api/v1/can/buses/{BUS}", json_body={"notes": "x"},
                                headers=bearer)
        assert code == 200 and st.can.hub(BUS) is hub, body
        print("CAN: adapter settings set on a running bus are a live change of it, without a "
              "restart of its hub  OK")

        out = rl(live.save_default(st, mappings=(), can_buses=[BUS]))
        assert out.saved and on_disk(st)["can_buses"][0]["bus"]["bitrate"] == 250000
        assert st.can.hub(BUS) is hub and not live.can_bus_change(st, BUS)
        assert audit(st)[-1][2] == "can_bus_save_default"
        code, _h, body = a.call("PUT", f"/api/v1/can/buses/{BUS}/settings",
                                json_body={"bitrate": 500000}, headers=bearer)
        assert code == 200 and st.can.hub(BUS) is hub
        rl(live.revert(st, can_buses=[BUS], mappings=()))
        new_hub = st.can.hub(BUS)
        assert new_hub is not None and new_hub is not hub, "revert starts the hub afresh"
        assert new_hub.snapshot()["settings"]["wanted"]["bitrate"] == 250000
        assert st.config.get_can_bus(BUS).bus.bitrate == 250000
        assert audit(st)[-1][2] == "can_bus_revert"
        print("CAN: save_default keeps the settings; revert starts the hub afresh with the "
              "saved ones  OK")

        # settings taken by a hub that was started afresh meanwhile: it takes them as any
        # change of the section, starting afresh again
        old_hub = st.can.hub(BUS)
        assert rl(st.can.restart(BUS)) == ""
        restarted = st.can.hub(BUS)
        assert restarted is not old_hub
        assert rl(live.can_settings_live(st, BUS, old_hub, {"bitrate": 500000}))
        now_hub = st.can.hub(BUS)
        assert now_hub is not None and now_hub is not restarted
        assert now_hub.snapshot()["settings"]["wanted"]["bitrate"] == 500000
        assert st.can._given[BUS]["bus"]["bitrate"] == 500000
        rl(live.revert(st, can_buses=[BUS]))
        print("CAN: settings a hub took just before it started afresh reach the new hub  OK")

        # a database file: detached live while the default attaches it, it stays
        from tests._can_db import DBC
        dbs = os.path.join(st.can.can_dir, BUS, "db")
        for name in ("x.dbc", "y.dbc"):
            code, _h, body = a.call("PUT", f"/api/v1/can/buses/{BUS}/databases/{name}",
                                    headers={**bearer, "Content-Type": "text/plain"},
                                    raw_body=DBC.encode())
            assert code == 201, (code, body[:300])
        rl(live.save_default(st, can_buses=[BUS]))   # (x and y attached by default)
        code, _h, body = a.call("DELETE", f"/api/v1/can/buses/{BUS}/databases/x.dbc",
                                headers=bearer)
        out = json.loads(body)
        assert code == 200 and out["kept"] is True and out["deleted"] == "x.dbc", out
        assert os.path.isfile(os.path.join(dbs, "x.dbc")), "the default still attaches it"
        assert "x.dbc" not in st.config.get_can_bus(BUS).signals.databases
        rl(live.save_default(st, can_buses=[BUS]))
        assert not os.path.exists(os.path.join(dbs, "x.dbc")), "attached by neither: deleted"
        code, _h, body = a.call("DELETE", f"/api/v1/can/buses/{BUS}/databases/y.dbc",
                                headers=bearer)
        assert code == 200 and json.loads(body)["kept"] is True, body
        rl(live.revert(st, can_buses=[BUS]))
        assert os.path.isfile(os.path.join(dbs, "y.dbc")), "attached again: kept"
        code, _h, body = a.call("PUT", f"/api/v1/can/buses/{BUS}/databases/z.dbc",
                                headers={**bearer, "Content-Type": "text/plain"},
                                raw_body=DBC.encode())
        assert code == 201 and os.path.isfile(os.path.join(dbs, "z.dbc"))
        rl(live.revert(st, can_buses=[BUS]))
        assert not os.path.exists(os.path.join(dbs, "z.dbc")), "attached live only: reverted"
        print("CAN: a database file stays while the default attaches it, and goes once "
              "neither layer does (save as default, back to default)  OK")

        # the same right after the attach while the file is still held open, as Windows
        # refuses to delete a file the signals' reload (a parser process) still reads: the
        # revert waits for that reload, and tries a held file again for a while
        from ser2netweb.can import signals as can_signals
        code, _h, body = a.call("PUT", f"/api/v1/can/buses/{BUS}/databases/w.dbc",
                                headers={**bearer, "Content-Type": "text/plain"},
                                raw_body=DBC.encode())
        assert code == 201, body
        real_remove, refused = can_signals.DatabaseStore.remove, []
        sigs = st.can.extras(BUS).signals
        real_wait, waited = type(sigs).wait_loaded, []

        def held(store, name):
            if len(refused) < 3:   # (held: a sharing violation, as Windows answers)
                refused.append(name)
                raise PermissionError(13, "The process cannot access the file because it "
                                          "is being used by another process", name)
            return real_remove(store, name)

        def wait_loaded(signals, timeout=30.0):
            waited.append(timeout)
            return real_wait(signals, timeout)
        can_signals.DatabaseStore.remove = held
        type(sigs).wait_loaded = wait_loaded
        try:
            rl(live.revert(st, can_buses=[BUS]))
        finally:
            can_signals.DatabaseStore.remove = real_remove
            type(sigs).wait_loaded = real_wait
        assert refused == ["w.dbc"] * 3 and waited, (refused, waited)
        assert not os.path.exists(os.path.join(dbs, "w.dbc")), "held for a moment: deleted"
        print("CAN: a database file still read (held open, as on Windows) right after its "
              "attach is deleted all the same once it is free  OK")

        folder = os.path.join(st.can.can_dir, BUS)
        db = touch(os.path.join(folder, "db", "x.dbc"))
        code, _h, body = a.call("DELETE", f"/api/v1/can/buses/{BUS}", headers=bearer)
        assert code == 200 and st.config.get_can_bus(BUS) is None, body
        assert os.path.exists(db), "a live delete keeps <data>/can/<id>/"
        assert live.can_bus_change(st, BUS) == "removed"
        rl(live.revert(st, can_buses=[BUS], mappings=()))
        assert st.config.get_can_bus(BUS) is not None and os.path.exists(db)
        assert st.can.hub(BUS) is not None, "back, and running"
        a.call("DELETE", f"/api/v1/can/buses/{BUS}", headers=bearer)
        rl(live.save_default(st, can_buses=[BUS], mappings=()))
        assert not os.path.exists(folder) and "can_buses" not in on_disk(st)
        print("CAN: a live delete keeps the bus's folder (a revert brings it back running); "
              "saved as default, the folder goes  OK")

        # a bus made live and deleted: nothing can bring it back, its files go at once
        code, _h, body = a.call("POST", "/api/v1/can/buses", headers=bearer, json_body={
            "name": "made", "adapter": {"backend": "sim", "channel": "s2n-live-2"},
            "bus": {"bitrate": 125000, "listen_only": True}})
        made = json.loads(body)["id"]
        assert code == 201, body
        touch(os.path.join(st.can.can_dir, made, "db", "m.dbc"))
        assert a.call("DELETE", f"/api/v1/can/buses/{made}", headers=bearer)[0] == 200
        assert not os.path.exists(os.path.join(st.can.can_dir, made))
        assert not st.live_changes()
        print("CAN: a bus made live and deleted goes with its folder at once  OK")


# ---------------------------------------------------------------- accepted while broken
def _clash_start(d: str, name: str):
    """A and B on one port in config.json: accepted at start (tolerate_problems)."""
    p = free_port()
    path = os.path.join(d, name, "config.json")
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"users": [admin()], "mappings": [mapping(A, "alpha", p),
                                                    mapping(B, "beta", p)]}, fh)
    store = ConfigStore(path)
    cfg = store.load()
    assert cfg.tolerate_problems(), "the clash is accepted at start"
    return AppState(store, cfg)


async def _still_editable(state: AppState, what: str) -> None:
    async with state.edit_config():
        state.config.trace_max_age_days = 9
    await replace(state, A, name="alpha2")
    await live.save_default(state, mappings=[B])
    assert not live.mapping_change(state, B), what


async def _tolerated(d: str) -> None:
    # a reload of a file that fixed the clash, while a live change of B keeps it
    state = _clash_start(d, "reload")
    await replace(state, B, name="beta-live")
    disk = on_disk(state)
    disk["mappings"][1]["network"]["port"] = free_port()
    with open(state.store.path, "w", encoding="utf-8") as fh:
        json.dump(disk, fh)
    ok, text = await reload_config(state, "test")
    assert ok, text
    await _still_editable(state, "after a reload")
    # a backup restore of the same
    state = _clash_start(d, "restore")
    await replace(state, B, name="beta-live")
    restored = AppConfig.from_dict(on_disk(state))
    restored.mappings[1].network.port = free_port()
    async with state.edit_config():
        live.rebase(state, restored.mappings, restored.can_buses)
    await _still_editable(state, "after a restore")
    print("accepted while broken: after a reload or a restore that fixed a clash a live "
          "change keeps, every later edit (another section, a mapping, its save as default) "
          "still works  OK")


def test_tolerated() -> None:
    run(_tolerated)


# ---------------------------------------------------------------- the edit rules
def refused(coro_or_fn, *words):
    async def check():
        try:
            await coro_or_fn
        except ConfigError as e:
            assert all(w in str(e) for w in words), str(e)
            return str(e)
        raise AssertionError(f"accepted, expected a refusal naming {words}")
    return check()


async def _edit_rules(d: str) -> None:
    from ser2netweb.config import PortPool
    pa, qa, pb, qb = free_port(), free_port(), free_port(), free_port()
    pc, pd, pg = free_port(), free_port(), free_port()
    mq = {"enabled": True, "host": "broker.lan", "client_id": "same-id"}
    state = make_state(d, mappings=[
        mapping(A, "alpha", pa), mapping(B, "beta", pb),
        mapping(C, "gamma", pc, enabled=True, mqtt=dict(mq, base_topic="c")),
        mapping(D, "delta", pd, enabled=True, mqtt=dict(mq, client_id="d", base_topic="d"))])
    # A runs on another port; the admin UI moves to A's saved port (no check against
    # mappings there): a reload of the untouched file compares it with the defaults, and a
    # revert of A is refused
    await replace(state, A, network__port=qa)
    async with state.edit_config():
        state.config.admin_ui.port = pa
    ok, text = await reload_config(state, "SIGHUP")
    assert ok, text
    await refused(live.revert(state, mappings=[A]), "admin UI's port")
    assert state.config.get_mapping(A).network.port == qa, "nothing changed"
    # a port pool on B's saved port is refused, as on a port a mapping that runs has
    await replace(state, B, network__port=qb)
    before = raw(state)
    await refused(ops.save_pools(state, [PortPool(name="r", bind_ip="127.0.0.1", port=pb)]),
                  "listening port of mapping 'beta'")
    assert raw(state) == before
    # D (enabled by default) is stopped live; C takes D's MQTT client ID: fine live, and
    # refused as a default next to D's
    async with state.edit_config():
        state.config.get_mapping(D).enabled = False
    await replace(state, C, mqtt__client_id="d")
    await refused(live.save_default(state, mappings=[C]), "'d'")
    assert state.saved.get_mapping(C).mqtt.client_id == "same-id" and raw(state) == before
    # Copy keeps clear of the defaults: G is deleted live, its port taken by nobody live
    async with state.edit_config():
        state.config.mappings.append(MappingConfig.from_dict(mapping(G, "eps", pg)))
    await live.save_default(state, mappings=[G])
    await ops.delete_mapping(state, G)
    src = MappingConfig.from_dict(mapping(F, "zeta", pg))
    assert ops.copy_of(state.config, src).network.port == pg, "free live"
    dup = ops.copy_of(state.config, src, state.disk_config())
    assert dup.network.port != pg and dup.name == "zeta (copy)", dup.network.port
    print("edit rules: a revert onto the admin UI's port, a pool on a mapping's saved port "
          "and a default sharing an MQTT client ID are refused; a reload of an untouched "
          "file and Copy look at the defaults  OK")


def test_edit_rules() -> None:
    run(_edit_rules)


# ---------------------------------------------------------------- files of what is gone
async def _gone_files(d: str) -> None:
    state = make_state(d, mappings=[mapping(A, "alpha", free_port()),
                                    mapping(B, "beta", free_port())])
    # made live, deleted: its files go at once
    async with state.edit_config():
        state.config.mappings.append(MappingConfig.from_dict(mapping(C, "gamma", free_port())))
    files = [touch(state.mapping_log_path(C)),
             touch(os.path.join(state.traces_dir, f"{C}-gamma.log"))]
    await ops.delete_mapping(state, C)
    assert not any(os.path.exists(f) for f in files) and not state.live_changes()
    # deleted live, then new defaults without it (a reload): gone for good, files too
    files = [touch(state.mapping_log_path(B)),
             touch(os.path.join(state.traces_dir, f"{B}-beta.log"))]
    await ops.delete_mapping(state, B)
    assert all(os.path.exists(f) for f in files)
    disk = on_disk(state)
    disk["mappings"] = disk["mappings"][:1]
    with open(state.store.path, "w", encoding="utf-8") as fh:
        json.dump(disk, fh)
    ok, text = await reload_config(state, "test")
    assert ok and not state.live_changes(), text
    assert not any(os.path.exists(f) for f in files)
    await state.supervisor.stop_all()
    print("files: a mapping made live and deleted, or deleted live and dropped by a reload, "
          "goes with its log and traces at once  OK")


def test_gone_files() -> None:
    run(_gone_files)


# ---------------------------------------------------------------- ids written at start
async def _ids(d: str) -> None:
    from ser2netweb import runtime
    path = os.path.join(d, "config.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"users": [admin()], "secret_key": "k" * 64, "instance_id": "i" * 16,
                   "admin_ui": {"bind_ip": "127.0.0.1", "port": free_port()},
                   "mappings": [{k: v for k, v in mapping(A, "noid", free_port()).items()
                                 if k != "id"}]}, fh)
    env = {k: os.environ.pop(k) for k in ("SER2NETWEB_BIND_IP", "SER2NETWEB_PORT")
           if k in os.environ}
    try:
        store, cfg = runtime.prepare_config(path)
        written = on_disk(AppState(store, cfg))["mappings"][0].get("id")
        assert written == cfg.mappings[0].id, "the new id is written at start"
        state = AppState(store, cfg)
        await replace(state, written, name="noid-live")
        ok, text = await reload_config(state, "test")
        assert ok and [m.name for m in state.config.mappings] == ["noid-live"], text
        _store, again = runtime.prepare_config(path)
        assert again.mappings[0].id == written and not again.ids_created
    finally:
        os.environ.update(env)
    print("ids: a mapping without an id in config.json gets one written at start, so a "
          "reload finds its live change again  OK")


def test_ids() -> None:
    run(_ids)


# ---------------------------------------------------------------- a failed write
async def _save_fails(d: str) -> None:
    state = make_state(d, mappings=[mapping(A, "alpha", free_port()),
                                    mapping(B, "beta", free_port())])
    log = touch(state.mapping_log_path(B))
    await replace(state, A, name="alpha-live")
    await ops.delete_mapping(state, B)
    saved = [(id(m), m.to_dict()) for m in state.saved.mappings]
    before = raw(state)
    real = state.store.save

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    state.store.save = full
    try:
        await refused(live.save_default(state, None, None), "Could not save config.json")
    finally:
        state.store.save = real
    assert [(id(m), m.to_dict()) for m in state.saved.mappings] == saved, "saved layer back"
    assert raw(state) == before and os.path.exists(log), "nothing written, nothing deleted"
    assert state.live_changes().mappings == {A: "changed", B: "removed"}
    out = await live.save_default(state, None, None)
    assert out.saved and not os.path.exists(log) and not state.live_changes()
    lm, sm = state.config.get_mapping(A), state.saved.get_mapping(A)
    assert lm is not sm and lm.network is not sm.network and lm.options is not sm.options
    print("a save_default whose write fails changes nothing (the defaults, the files); "
          "saved, live and default share no object  OK")


def test_save_fails() -> None:
    run(_save_fails)


# ---------------------------------------------------------------- a restore's runners
async def _restore_runners(d: str) -> None:
    pa, pb = free_port(), free_port()
    state = make_state(d, mappings=[mapping(A, "alpha", pa, enabled=True)])
    first = state.store.backup_names()[0]
    await state.supervisor.start_all(state.config)
    try:
        # the default moves to another port (here by a reload), A has no live change
        disk = on_disk(state)
        disk["mappings"][0]["network"]["port"] = pb
        with open(state.store.path, "w", encoding="utf-8") as fh:
            json.dump(disk, fh)
        ok, text = await reload_config(state, "test")
        assert ok and state.supervisor.get_runner(A).mapping.network.port == pb, text
        app = build_app(state)
        user = state.config.get_user("admin")
        cookie = auth.issue_session(state.config.secret_key, 3600, "admin", user.pwd_version)
        st, _h, body = await call(app, "POST", "/settings/backups/restore", {"name": first},
                                  headers={"Content-Type": "application/x-www-form-urlencoded",
                                           "Cookie": f"ser2net_csrf={CSRF}; "
                                                     f"ser2net_session={cookie}"})
        assert st in (200, 303), (st, body[-500:])
        assert state.supervisor.get_runner(A).mapping.network.port == pa, "runs the default"
        assert state.config.get_mapping(A).network.port == pa and not state.live_changes()
    finally:
        await state.supervisor.stop_all()
    print("backup restore: a mapping without a live change runs its restored default  OK")


def test_restore_runners() -> None:
    run(_restore_runners)


# ---------------------------------------------------------------- an older config.json
async def _upgrade(d: str) -> None:
    for name in ("config-2.7.1.json", "config-2.8.0.json"):
        path = os.path.join(d, name.replace(".json", ""), "config.json")
        os.makedirs(os.path.dirname(path))
        shutil.copy(os.path.join(REPO, "tests", "fixtures", name), path)
        store = ConfigStore(path)
        cfg = store.load()
        cfg.tolerate_problems()
        state = AppState(store, cfg)
        assert cfg.mappings and not state.live_changes(), name
        loaded = [m.to_dict() for m in cfg.mappings]
        await replace(state, cfg.mappings[0].id, name="renamed live")
        async with state.edit_config() as edit:
            cfg.trace_max_age_days = 5
        assert edit.saved and not edit.live
        assert on_disk(state)["mappings"] == loaded, "the file's mappings as they were loaded"
        assert on_disk(state)["trace_max_age_days"] == 5, name
    print("upgrade: an older config.json loads with live == saved, and a save writes its "
          "mappings as they were loaded, not a live change  OK")


def test_upgrade() -> None:
    run(_upgrade)


# ---------------------------------------------------------------- the guard
def _direct_saves(source: str, path: str) -> list[str]:
    """Where `source` writes config.json other than through AppState.write_config: a
    reference to <x>.store.save outside write_config (state.py), or a call of a `save`
    with state.config / self.config among its arguments."""
    found: list[str] = []
    tree = ast.parse(source)

    def is_live(node: ast.AST) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "config"
                and isinstance(node.value, ast.Name) and node.value.id in ("state", "self"))

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if (isinstance(node, ast.Attribute) and node.attr == "save"
                and isinstance(node.value, ast.Attribute) and node.value.attr == "store"
                and not (path.endswith(os.path.join("ser2netweb", "state.py"))
                         and func == "write_config")):
            found.append(f"{path}:{node.lineno}: {ast.unparse(node)} outside write_config")
        if isinstance(node, ast.Call):
            target = node.func
            saving = isinstance(target, ast.Attribute) and target.attr == "save"
            if not saving and node.args:   # asyncio.to_thread(<x>.save, ...)
                first = node.args[0]
                saving = isinstance(first, ast.Attribute) and first.attr == "save"
            if saving and any(is_live(arg) for arg in list(node.args)
                              + [k.value for k in node.keywords]):
                found.append(f"{path}:{node.lineno}: {ast.unparse(node)}")
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, "")
    return found


def test_no_direct_saves() -> None:
    planted = ("def f(state, store):\n    store.save(state.config)\n"
               "async def g(self):\n    await asyncio.to_thread(self.store.save, self.config)\n")
    assert len(_direct_saves(planted, "x.py")) == 3, _direct_saves(planted, "x.py")
    found = []
    for dirpath, dirs, files in os.walk(os.path.join(REPO, "ser2netweb")):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        for fn in files:
            if fn.endswith(".py"):
                path = os.path.join(dirpath, fn)
                with open(path, encoding="utf-8") as fh:
                    found += _direct_saves(fh.read(), os.path.relpath(path, REPO))
    assert not found, "config.json written from the live configuration (use " \
        "AppState.write_config):\n" + "\n".join(found)
    print("guard: config.json is written only through AppState.write_config (the disk "
          "view)  OK")


def main() -> None:
    test_no_direct_saves()
    test_edits()
    test_save_and_revert()
    test_clashes()
    test_restart()
    test_updates()
    test_writers()
    test_capture()
    test_rebase()
    test_import()
    test_tolerated()
    test_edit_rules()
    test_gone_files()
    test_ids()
    test_save_fails()
    test_restore_runners()
    test_upgrade()
    test_can()
    print("\nPASS: live and default settings")


if __name__ == "__main__":
    main()
