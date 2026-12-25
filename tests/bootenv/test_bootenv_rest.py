"""The bootloader environment through the REST API (/api/v1/bootenv, /api/v1/mappings/{id}/
bootenv...) and the pages' calls (/api/...), in-process, on mappings whose serial ports are
simulated U-Boot boards (tests/_uboot_sim.py as tests/_device.py devices: any OS):

  * /info lists `bootloader-env`, OpenAPI has the paths;
  * permissions (decision 7a): a viewer (token or session) gets nothing; an operator reads
    profiles (credentials REDACTED) and snapshots, pulls, applies a saved profile in merge
    mode, sets single variables, returns a board to its default environment in the mode
    the admin chose; exact / factory / force / a RAM address / a text need an admin;
    profiles and defaults are an admin's; a token with the scope bootenv-apply reaches only
    these calls, applies in every mode, and edits no profile;
  * profiles: added, the secrets stored but shown REDACTED, REDACTED in a PUT keeps them, a
    profile in use can't be deleted, a slow regex refused, written to config.json at once;
  * pull (GET .../bootenv?wait=), snapshots, a difference against a profile;
  * one-shot apply from a text file (multipart, text/plain with values.* in the query),
    ?wait= over 60 refused, save_as_profile;
  * the default environment: assigned, its difference with the board, POST .../apply with
    no profile applies it (an operator, in exact mode as chosen), 404 without one;
  * single variables (GET / PUT / DELETE, also serial#, board — still the variable, the
    board's settings are .../bootloader — and .../vars/{name});
  * a reset by DTR pulse on a board that booted past its bootloader (the mapping's board
    settings, set by an admin: 3.8.0);
  * bulk with targets; jobs, transcript, stop; the audit records;
  * the Bootloader page's old address (to Settings), Settings → Bootloader profiles per
    role and the console's button;
  * the review's regressions: a name with ; $ never makes a job (400); an operator's
    `expect` can't replace the admin's identity keys, and only identity keys are taken;
    an operator names only the mapping's default profile (?profile=); the pages read a
    variable with a POST; the scope reaches only its routes (not a POST to
    .../bootenv); the dirty mark is an admin's to clear.

Run: python3 tests/test_bootenv_rest.py
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from unittest import mock

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies
from tests._bootenv_boards import boards
from tests._device import _fast_pause
from tests._uboot_sim import UBootSim, device_sim

from ser2netweb.config import REDACTED
from ser2netweb.engine import serial_io, serial_link
from ser2netweb.history import capture
from ser2netweb.history import records as R
from ser2netweb.history.manager import mapping_key
from ser2netweb.history.reader import HistoryReader
from ser2netweb.web.auth import hash_password, hash_token

PW = "bootenv-rest-pw-1"
CSRF = "bootenv-rest-csrf"
VIEW_T, OP_T, ADMIN_T, SCOPE_T = "s2n_bview", "s2n_bop", "s2n_badmin", "s2n_bscope"
MULTI_T = "s2n_bmulti"   # a token with several scopes (3.6.0): Fleet: monitor + Bootloader: apply
A, B, C = "map_a", "map_b", "map_c"


def token(tid, name, raw, role):
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def free_ports(n):
    import socket
    out, socks = [], []
    for _ in range(n):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        out.append(s.getsockname()[1])
        socks.append(s)
    for s in socks:
        s.close()
    return out


def config(ports):
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    maps = [{"id": mid, "name": mid[4:], "serial": {"port": f"/dev/{mid}"},
             "network": {"bind_ip": "127.0.0.1", "port": port}}
            for mid, port in zip((A, B, C), ports, strict=True)]
    # (3.8.0: each mapping a U-Boot board with short timeouts — its own settings)
    return {"users": users, "mappings": maps,
            "bootenv": {"boards": boards((A, B, C), options=QUICK)},
            "api_tokens": [token("00000000000000b1", "monitor", VIEW_T, "viewer"),
                           token("00000000000000b2", "robot", OP_T, "operator")],
            "personal_tokens": [{"id": "00000000000000b3", "name": "root",
                                 "sha256": hash_token(ADMIN_T), "role": "admin",
                                 "user": "admin", "source": "local", "created": time.time(),
                                 "expires": 0}],
            "scoped_api_tokens": [{"id": "00000000000000b4", "name": "provision",
                                   "sha256": hash_token(SCOPE_T), "scope": "bootenv-apply",
                                   "created": time.time(), "expires": 0},
                                  {"id": "00000000000000b5", "name": "fleet-and-boot",
                                   "sha256": hash_token(MULTI_T), "scope": "fleet-monitor",
                                   "scopes": ["fleet-monitor", "bootenv-apply"],
                                   "created": time.time(), "expires": 0}]}


class Client:
    def __init__(self, a, token_="", user="", lang="en"):
        self.a = a
        self.ui = not token_
        if token_:
            self.headers = {"Authorization": f"Bearer {token_}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                      f"{cookies(h)['ser2net_session'][0]}; ser2net_lang={lang}",
                            "X-CSRF-Token": CSRF}

    def call(self, method, path, body=None, raw=None, headers=None):
        base = "/api" if self.ui else "/api/v1"
        st, h, text = self.a.call(method, base + path, json_body=body, raw_body=raw,
                                  headers={**self.headers, **(headers or {})})
        try:
            return st, json.loads(text)
        except ValueError:
            return st, text


def r_jobs(a):
    return a.state.bootenv.listing()


def done(st, out):
    assert st == 200 and out["status"]["state"] == "done", (st, json.dumps(out)[:3000])
    return out["status"]["result"]["bootenv"]


def audit(a):
    try:
        with open(a.state.audit_path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


QUICK = {"timeout_s": 5, "autoboot": {"timeout_s": 10}}
# (with board settings as 3.7 profiles had them: accepted and kept, secrets REDACTED, not
# used — a mapping's board's are)
PROFILE = {"name": "base", "type": "uboot",
           "vars": {"bootdelay": "5", "ipaddr": "{ip}", "serverip": "10.0.0.1"},
           "params": [{"name": "ip", "kind": "ipv4"}],
           "options": {"timeout_s": 5, "autoboot": {"timeout_s": 10}},
           "credentials": {"stop_string": "hunter2"}}


def test_bootenv_rest():
    env = {"bootdelay": "2", "loadaddr": "0x40200000", "serial#": "SA", "extra": "x"}
    sims = {A: UBootSim(env=dict(env)), B: UBootSim(env={**env, "serial#": "SB"}),
            C: UBootSim(env={**env, "serial#": "SC"}, bootdelay=1)}
    devices = {f"/dev/{mid}": device_sim(sim) for mid, sim in sims.items()}

    async def open_any(settings):
        dev = devices.get(settings.port)
        if dev is None:
            raise OSError(2, f"could not open port {settings.port}")
        return await dev.open(settings)

    with App(config(free_ports(3))) as a, \
            mock.patch.object(serial_io, "open_serial", open_any), \
            mock.patch.object(serial_link.Backoff, "pause", _fast_pause):
        for sim in sims.values():
            sim.state = "prompt"
        for d in devices.values():
            a.loop.run_until_complete(d.start())
        a.loop.run_until_complete(a.state.write_config())
        # (the traffic history records the mappings, as in production: _job_sessions)
        a.loop.run_until_complete(a.state.history.start())
        a.loop.run_until_complete(a.state.supervisor.start_all(a.state.config))
        end = time.monotonic() + 15
        while not all(d.is_open for d in devices.values()):
            assert time.monotonic() < end
            a.loop.run_until_complete(asyncio.sleep(0.05))
        try:
            _checks(a, sims)
        finally:
            a.loop.run_until_complete(a.state.sequences.stop_all())
            for d in devices.values():
                a.loop.run_until_complete(d.close())
            a.loop.run_until_complete(a.state.supervisor.stop_all())
            a.loop.run_until_complete(a.state.history.close())


def _multi_scope(a, sims):
    """A token with several scopes, bootenv-apply among them (3.6.0, #216 with #213): it
    applies as the scope alone does (an admin's modes too), reaches its other scope's
    routes, and nothing else."""
    multi = Client(a, MULTI_T)
    st, out = multi.call("POST", f"/mappings/{A}/bootenv/apply?wait=60",
                         {"profile": "exact1", "mode": "exact"})
    done(st, out)
    st, out = multi.call("GET", f"/mappings/{A}/bootenv/default")
    assert st in (200, 404), (st, out)   # (reached: no default yet is a 404 of its own)
    st, h, text = a.call("GET", "/api/v1/status", headers=multi.headers)
    assert st == 200, (st, text)         # (Fleet: monitor)
    for path in ("/api/v1/console/jobs", f"/api/v1/mappings/{A}", "/api/v1/history"):
        st, h, text = a.call("GET", path, headers=multi.headers)
        assert st == 403 and "Bootloader: apply" in text and "Fleet: monitor" in text, \
            (path, st, text)
    print("a token with several scopes, Bootloader: apply among them, applies in every "
          "mode and reaches its other scope's routes, nothing else  OK")


def _line_events(a, mid):
    """What the mapping's traffic history holds now (its Recorder and store flushed)."""
    key = mapping_key(mid)
    capture.line_of(a.state, key).flush()
    store = a.state.history.store(key)
    assert store is not None, f"{mid} records its traffic"
    store.flush().result(60)
    with HistoryReader(os.path.join(a.state.history.folder, key)) as r:
        return [e for e in r.iter_events() if e.type != R.SNAPSHOT]


def _job_sessions(a):
    """The bootloader jobs above wrote to map_a as sessions of kind "job" in its traffic
    history, in the name of who started them (never session 0, ser2netweb's own)."""
    evs = _line_events(a, A)
    jobs = {e.sid: e.attrs for e in evs if e.type == R.SESSION_OPEN
            and e.attrs.get("kind") == "job"}
    users = {(s.get("user"), s.get("auth")) for s in jobs.values()}
    assert ("api-token:robot", "token") in users and \
        ("api-token:provision", "token") in users and \
        ("api-token:fleet-and-boot", "token") in users, users
    sent = [e for e in evs if e.type == R.TO_DEVICE]
    assert sent and all(e.sid in jobs for e in sent), \
        [(e.sid, bytes(e.data[:20])) for e in sent if e.sid not in jobs][:5]
    by_job = {sid: sum(len(e.data) for e in sent if e.sid == sid) for sid in jobs}
    closes = {e.sid: e.attrs for e in evs if e.type == R.SESSION_CLOSE and e.sid in jobs}
    assert closes and all(c.get("reason") == "done" and c.get("bytes_in") == by_job[sid]
                          for sid, c in closes.items()), (closes, by_job)
    assert all(s.get("job") and s.get("peer") == "127.0.0.1" and s.get("job_kind") == "bootenv"
               and s.get("title") for s in jobs.values()), jobs
    # each job: job-start, hold-start (it holds the port), hold-end (what others lost
    # meanwhile), job-end (its result), in its session, by its user
    line_events = [e for e in evs if e.type == R.LINE_EVENT and e.sid in jobs]
    for sid, s in jobs.items():
        mine = [e.attrs.get("what") for e in line_events if e.sid == sid]
        mine = [w for w in mine if w in ("job-start", "hold-start", "hold-end", "job-end")]
        assert mine == ["job-start", "hold-start", "hold-end", "job-end"], (sid, mine)
        end = next(e.attrs for e in line_events if e.sid == sid
                   and e.attrs.get("what") == "job-end")
        assert end.get("state") == "done" and end.get("job") == s["job"] and \
            end.get("user") == s["user"] and end.get("discarded") == 0, end
    print("traffic history: a bootloader job is a session of kind job in its starter's name "
          "(the token, its address, the job's id, kind and title): job-start, its hold, "
          "job-end with its result; every byte it sent is its own, counted at its close  OK")


def _checks(a, sims):
    view, op, admin, scoped = (Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T),
                               Client(a, SCOPE_T))
    ui_op, ui_admin, ui_view = Client(a, user="op"), Client(a, user="admin"), Client(a, user="view")

    # ---- /info, OpenAPI
    st, h, text = a.call("GET", "/api/v1/info", headers=op.headers)
    info = json.loads(text)
    # (a preview in 3.6.0: the feature flag stays, /info's "preview" names it; 3.8.0's
    # board settings too)
    assert "bootloader-env" in info["features"] and info["preview"] == ["bootloader-env",
                                                                        "bootloader-board"]
    assert set(info["preview"]) <= set(info["features"])
    st, h, text = a.call("GET", "/api/v1/openapi.json", headers=op.headers)
    assert "preview" in json.loads(text)["components"]["schemas"]["Info"]["properties"]
    paths = json.loads(text)["paths"]
    for p in ("/bootenv/profiles", "/bootenv/settings", "/mappings/{mid}/bootenv",
              "/mappings/{mid}/bootenv/apply", "/mappings/{mid}/bootloader",
              "/bootenv/rows",
              "/mappings/{mid}/bootenv/{name}", "/bootenv/apply-bulk", "/bootenv/jobs/{jid}"):
        assert p in paths, p

    # ---- viewers: nothing
    for c in (view, ui_view):
        st, out = c.call("GET", "/bootenv/profiles")
        assert st == 403, (st, out)
    st, out = view.call("GET", f"/mappings/{A}/bootenv")
    assert st == 403

    # ---- profiles: an admin's; secrets REDACTED
    st, out = op.call("POST", "/bootenv/profiles", PROFILE)
    assert st == 403
    st, out = scoped.call("POST", "/bootenv/profiles", PROFILE)
    assert st == 403, (st, out)
    st, out = admin.call("POST", "/bootenv/profiles", PROFILE)
    assert st == 201 and out["credentials"]["stop_string"] == REDACTED, (st, out)
    assert out["legacy_board"] is True, out
    with open(a.state.store.path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["bootenv"]["profiles"]["base"]["credentials"]["stop_string"] == "hunter2"
    st, out = op.call("GET", "/bootenv/profiles/base")
    assert st == 200 and "hunter2" not in json.dumps(out)
    st, out = admin.call("PUT", "/bootenv/profiles/base", {**out, "description": "lab"})
    assert st == 200 and out["description"] == "lab"
    assert a.state.config.bootenv["profiles"]["base"]["credentials"]["stop_string"] == "hunter2"
    st, out = admin.call("POST", "/bootenv/profiles", {**PROFILE, "name": "slow",
                                                        "options": {"autoboot": {"regex": "(a+)+$"}}})
    assert st == 400 and "too slow" in out["detail"], (st, out)
    st, out = admin.call("POST", "/bootenv/profiles", {**PROFILE, "name": "broken",
                                                        "options": {"autoboot": {"regex": "("}}})
    assert st == 400 and "not a valid regular expression" in out["detail"], (st, out)
    assert out["path"] == "options.autoboot.regex", out
    st, out = admin.call("POST", "/bootenv/profiles", {**PROFILE, "name": "bad",
                                                        "vars": {"a b": "1"}})
    assert st == 400 and out["path"].startswith("vars."), out
    st, out = ui_admin.call("POST", "/bootenv/profiles", {"name": "exact1", "vars": {
        "bootdelay": "1", "loadaddr": "0x40200000"}, "options": {"timeout_s": 5}})
    assert st == 201, (st, out)

    # ---- pull, snapshots, a difference
    st, out = op.call("GET", f"/mappings/{A}/bootenv?wait=30")
    pulled = done(st, out)
    assert pulled["identity"]["serial#"] == "SA" and pulled["vars"]["extra"] == "x"
    st, out = op.call("GET", f"/bootenv/snapshots?mapping={A}")
    assert st == 200 and out["snapshots"][0]["id"] == pulled["snapshot"]
    st, out = op.call("GET", f"/bootenv/snapshots/{pulled['snapshot']}")
    assert out["vars"]["serial#"] == "SA"
    st, out = op.call("POST", "/bootenv/diff", {"a": {"snapshot": pulled["snapshot"]},
                                                "b": {"profile": "base"},
                                                "values": {"ip": "10.0.0.9"}, "only_b": True})
    assert st == 200 and {d["name"] for d in out["diff"]} == {"bootdelay", "ipaddr",
                                                               "serverip"}, out
    st, out = op.call("GET", "/mappings/nope/bootenv")
    assert st == 404

    # ---- apply: operator merge; exact, force, a text: admin or the scope
    st, out = op.call("POST", f"/mappings/{A}/bootenv/apply?wait=61", {"profile": "base"})
    assert st == 400 and "wait" in out["detail"]
    st, out = op.call("POST", f"/mappings/{A}/bootenv/apply?wait=60",
                      {"profile": "base", "values": {"ip": "10.0.0.31"}})
    res = done(st, out)
    assert res["persistent"] and sims[A].stored["ipaddr"] == "10.0.0.31"
    assert out["status_url"] == f"/api/v1/bootenv/jobs/{out['job']}"
    for body in ({"profile": "exact1", "mode": "exact"}, {"profile": "base", "force": True,
                                                         "values": {"ip": "10.0.0.31"}},
                 {"profile": "base", "ram_addr": "0x41000000", "values": {"ip": "10.0.0.31"}},
                 {"text": "a=1\n"}):
        st, out = op.call("POST", f"/mappings/{A}/bootenv/apply", body)
        assert st == 403, (body, st, out)
    st, out = ui_op.call("POST", f"/mappings/{A}/bootenv/apply", {"profile": "exact1",
                                                                  "mode": "exact"})
    assert st == 403
    st, out = op.call("POST", f"/mappings/{A}/bootenv/factory", {})
    assert st == 403
    st, out = scoped.call("POST", f"/mappings/{A}/bootenv/apply?wait=60",
                          {"profile": "exact1", "mode": "exact"})
    res = done(st, out)
    assert "extra" not in sims[A].stored and sims[A].stored["serial#"] == "SA"
    # the scope reaches nothing else
    for path in ("/api/v1/status", "/api/v1/console/jobs", f"/api/v1/mappings/{A}"):
        st, h, text = a.call("GET", path, headers=scoped.headers)
        assert st == 403 and "Bootloader: apply" in text, (path, st, text)
    st, h, text = a.call("POST", f"/api/v1/mappings/{A}/bootenv", headers=scoped.headers)
    assert st == 403 and "Bootloader: apply" in text, (st, text)
    _multi_scope(a, sims)
    _job_sessions(a)
    # the dirty mark: an admin's to clear
    st, out = op.call("DELETE", f"/mappings/{A}/bootenv/dirty")
    assert st == 403
    st, out = admin.call("DELETE", f"/mappings/{A}/bootenv/dirty")
    assert st == 200 and out["cleared"] is False, out

    # ---- one-shot apply from a text file (multipart; text/plain): written exactly as it
    # is ({name} in a text is no parameter; values for it are refused)
    boundary = "s2nboundary"
    form = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"mode\"\r\n\r\nmerge\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            "filename=\"env.txt\"\r\nContent-Type: text/plain\r\n\r\n"
            "hostname=b1\r\nbootargs=console=ttyS0\r\nlit={host} }{ ${x}\r\n# a comment\r\n"
            f"Environment size: 30/8000 bytes\r\n\r\n--{boundary}--\r\n").encode()
    st, out = scoped.call("POST", f"/mappings/{B}/bootenv/apply?wait=60", raw=form,
                          headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    done(st, out)
    assert sims[B].stored["hostname"] == "b1" and sims[B].stored["bootargs"] == "console=ttyS0"
    assert sims[B].stored["lit"] == "{host} }{ ${x}", sims[B].stored
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/apply?wait=60&values.v=7",
                         raw=b"x={v}\n", headers={"Content-Type": "text/plain"})
    assert st == 400 and "no parameters" in out["detail"], (st, out)
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/apply?wait=60"
                         "&save_as_profile=fromtext", raw=b"x={v}\n",
                         headers={"Content-Type": "text/plain"})
    done(st, out)
    assert sims[B].stored["x"] == "{v}" and "fromtext" in a.state.config.bootenv["profiles"]
    # (the profile made from it means the same text: its braces written {{v}})
    assert a.state.config.bootenv["profiles"]["fromtext"]["vars"]["x"] == "{{v}}"
    st, out = scoped.call("POST", f"/mappings/{B}/bootenv/apply?save_as_profile=other",
                          raw=b"x=1\n", headers={"Content-Type": "text/plain"})
    assert st == 403

    # ---- the reset queue's settings (#221): operators read them, admins change them
    st, out = op.call("GET", "/bootenv/settings")
    assert st == 200 and out["reset_queue"] == {"in_flight": 1, "gap_s": 1.0,
                                                "wait_max_s": 300.0}, out
    assert out["power_on_pending"] == {} and "queue" not in out, out
    for client in (op, scoped):
        st, out = client.call("PUT", "/bootenv/settings", {"reset_queue": {"gap_s": 2}})
        assert st == 403, (st, out)
    st, out = admin.call("PUT", "/bootenv/settings", {"reset_queue": {"gap_s": 99}})
    assert st == 400 and "gap_s" in json.dumps(out), out
    st, out = admin.call("PUT", "/bootenv/settings", {"queue": {}})
    assert st == 400, out
    for bad in ([], 0, False, "", None):   # (only a missing key means the defaults)
        st, out = admin.call("PUT", "/bootenv/settings", {"reset_queue": bad})
        assert st == 400, (bad, st, out)
    st, out = admin.call("PUT", "/bootenv/settings",
                         {"reset_queue": {"in_flight": 2, "gap_s": 0.5}})
    assert st == 200 and out["reset_queue"] == {"in_flight": 2, "gap_s": 0.5,
                                                "wait_max_s": 300.0}, out
    st, out = ui_admin.call("GET", "/bootenv/settings")
    assert st == 200 and out["reset_queue"]["in_flight"] == 2 and out["queue"] == {}, out
    with open(os.path.join(a.tmp, "config.json"), encoding="utf-8") as fh:
        assert json.load(fh)["bootenv"]["reset_queue"]["gap_s"] == 0.5
    st, out = admin.call("PUT", "/bootenv/settings", {"reset_queue": {}})
    assert st == 200 and out["reset_queue"]["in_flight"] == 1
    with open(os.path.join(a.tmp, "config.json"), encoding="utf-8") as fh:
        assert "reset_queue" not in json.load(fh).get("bootenv", {})   # (the defaults)
    # the two-step webhooks' URLs are secrets: REDACTED, kept when sent back — a board's
    # (the mapping's, 3.8.0) and a 3.7 profile's (kept, not used)
    two = {"type": "uboot", "options": {**QUICK, "reset": {"method": "webhook",
                                                            "webhook_mode": "two_step"}},
           "credentials": {"webhook_off_url": "http://pdu.lan/off?key=sekret",
                           "webhook_on_url": "http://pdu.lan/on?key=sekret"}}
    for c in (op, scoped):
        st, out = c.call("PUT", f"/mappings/{B}/bootloader", two)
        assert st == 403, (st, out)
    st, out = admin.call("PUT", f"/mappings/{B}/bootloader", two)
    assert st == 200 and out["board"]["credentials"]["webhook_off_url"] == REDACTED, out
    for c in (op, scoped):
        st, out = c.call("GET", f"/mappings/{B}/bootloader")
        assert st == 200 and out["may_edit"] is False and "sekret" not in json.dumps(out), out
    st, out = admin.call("PUT", f"/mappings/{B}/bootloader", out["board"])
    assert st == 200 and a.state.config.bootenv["boards"][B]["credentials"][
        "webhook_on_url"].endswith("sekret"), out
    st, out = admin.call("POST", "/bootenv/profiles", {
        "name": "pdu2", "vars": {"x": "1"},
        "options": {"reset": {"method": "webhook", "webhook_mode": "two_step"}},
        "credentials": {"webhook_off_url": "http://pdu.lan/off?key=sekret",
                        "webhook_on_url": "http://pdu.lan/on?key=sekret"}})
    assert st in (200, 201), out
    st, out = op.call("GET", "/bootenv/profiles/pdu2")
    assert out["credentials"]["webhook_off_url"] == "********" and "sekret" not in \
        json.dumps(out), out
    st, out = admin.call("PUT", "/bootenv/profiles/pdu2", {**out, "description": "x"})
    assert st == 200 and a.state.config.bootenv["profiles"]["pdu2"]["credentials"][
        "webhook_on_url"].endswith("sekret"), out
    st, out = admin.call("POST", "/bootenv/profiles", {
        "name": "pdu3", "vars": {}, "credentials": {"webhook_on_url": "http://{h}/on"}})
    assert st == 400 and "fixed host" in json.dumps(out), out
    st, out = op.call("GET", f"/mappings/{B}/bootenv/default")
    assert out["power_on_pending"] is None, out
    # a kept power-on request (#222 review H3): operators see it without the PDU's
    # address; admins send it again or cancel it (audited); none: 404
    from ser2netweb.bootenv import resetq
    for method in ("POST", "DELETE"):
        st, out = admin.call(method, f"/mappings/{B}/bootenv/power-on")
        assert st == 404, (method, st, out)
        st, out = op.call(method, f"/mappings/{B}/bootenv/power-on")
        assert st == 403, (method, st, out)
    a.state.bootenv.power.store.arm(B, resetq.record_of(
        mapping=B, mapping_name="b", profile="pdu2", values={}, outlet="o",
        on=resetq.HookRequest(step="on", url="http://pdu.lan/on?key=sekret", method="POST",
                              body="", header="X-Key: sekret"), job="j", by="admin"))
    st, out = op.call("GET", f"/mappings/{B}/bootenv/default")
    assert out["power_on_pending"]["profile"] == "pdu2" and "target" not in \
        out["power_on_pending"], out
    st, out = admin.call("GET", "/bootenv/settings")
    assert out["power_on_pending"][B]["target"] == "http://pdu.lan:80", out
    st, out = op.call("GET", "/bootenv/settings")
    assert "target" not in out["power_on_pending"][B], out
    assert "sekret" not in json.dumps(out), out   # (the pinned request is never shown)
    # (a newer record came meanwhile: the token shown is not the record's — refused)
    st, out = admin.call("DELETE", f"/mappings/{B}/bootenv/power-on?token=stale")
    assert st == 409, out
    # (a reset's own job still owns it: refused, with why)
    token = a.state.bootenv.power.store.get(B)["token"]
    a.state.bootenv.power._owners[B] = "job-x"
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/power-on")
    assert st == 409 and "job" in json.dumps(out), out
    st, out = admin.call("DELETE", f"/mappings/{B}/bootenv/power-on?token={token}")
    assert st == 409, out
    del a.state.bootenv.power._owners[B]
    # (#222 third review L8: the token is needed; use_current is a JSON boolean and needs
    # the token and the digest the page showed)
    st, out = admin.call("DELETE", f"/mappings/{B}/bootenv/power-on")
    assert st == 400 and "token" in json.dumps(out), out
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/power-on", {"use_current": "true"})
    assert st == 400, out
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/power-on", {"use_current": True})
    assert st == 400 and "expect" in json.dumps(out), out
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/power-on",
                         {"use_current": True, "token": "stale", "expect": "x"})
    assert st == 409 and "replaced" in json.dumps(out), out
    st, out = admin.call("DELETE", f"/mappings/{B}/bootenv/power-on?token={token}")
    assert st == 200 and out["cancelled"] and a.state.bootenv.power_pending(B) is None, out
    # a deleted mapping's record stays listed and can be cancelled by its id
    a.state.bootenv.power.store.arm("gone_map", {**resetq.record_of(
        mapping="gone_map", mapping_name="old board", profile="pdu2", values={},
        outlet="o", on=resetq.HookRequest(step="on", url="http://pdu.lan/on", method="POST",
                                          body=""), job="j", by="admin"), "state": "pending"})
    st, out = admin.call("GET", "/bootenv/settings")
    assert out["power_on_pending"]["gone_map"]["mapping_gone"] is True, out
    gone_token = a.state.bootenv.power.store.get("gone_map")["token"]
    st, out = admin.call("DELETE", f"/mappings/gone_map/bootenv/power-on?token={gone_token}")
    assert st == 200 and out["cancelled"], out
    # (#222's verification V-2: a key in the URL's path never reaches a view; the requests
    # are shown — the PDU and a URL fingerprint — only when a re-target is offered; N-b: a
    # stale confirmation's 409 carries what is there now)
    # (the record's request against the mapping's board settings: B's two-step webhook)
    a.state.bootenv.power.store.arm(B, {**resetq.record_of(
        mapping=B, mapping_name="b", profile="pdu2", values={}, outlet="o",
        on=resetq.HookRequest(step="on", url="http://pdu.lan/api/webhook/OLD-pathkey",
                              method="POST", body=""), job="j", by="admin"),
        "state": "pending"})
    st, out = admin.call("GET", "/bootenv/settings")
    seen = out["power_on_pending"][B]
    assert seen["current_digest"] and seen["request_shown"]["url"] == "http://pdu.lan:80/…" \
        == seen["current_shown"]["url"], seen
    assert "pathkey" not in json.dumps(out) and "sekret" not in json.dumps(out), out
    st, out = admin.call("POST", f"/mappings/{B}/bootenv/power-on",
                         {"use_current": True, "token": seen["token"], "expect": "x"})
    assert st == 409 and out["error"] == "changed", out
    assert out["power_on_pending"]["current_digest"] == seen["current_digest"], out
    assert "pathkey" not in json.dumps(out), out
    st, out = admin.call("DELETE", f"/mappings/{B}/bootenv/power-on?token={seen['token']}")
    assert st == 200 and out["cancelled"], out
    admin.call("DELETE", "/bootenv/profiles/pdu2")
    st, out = admin.call("PUT", f"/mappings/{B}/bootloader", {"type": "uboot",
                                                                 "options": QUICK})
    assert st == 200 and out["board"]["options"]["reset"]["method"] == "none", out
    # an unreadable power-on store: an alarm an admin acknowledges (audited)
    st, out = admin.call("DELETE", "/bootenv/power-on/unreadable")
    assert st == 404, out
    a.state.bootenv.power.store.unreadable = "power-on.json could not be read (test)"
    st, out = op.call("GET", "/bootenv/settings")
    assert "could not be read" in out["power_store_unreadable"], out
    st, out = op.call("DELETE", "/bootenv/power-on/unreadable")
    assert st == 403, out
    st, out = admin.call("DELETE", "/bootenv/power-on/unreadable")
    assert st == 200 and not a.state.bootenv.power.store.unreadable, out

    # ---- the default environment
    st, out = op.call("POST", f"/mappings/{B}/bootenv/apply", {})
    assert st == 404 and "default environment" in out["detail"]
    st, out = op.call("PUT", f"/mappings/{B}/bootenv/default", {"profile": "exact1"})
    assert st == 403
    st, out = admin.call("PUT", f"/mappings/{B}/bootenv/default",
                         {"profile": "exact1", "mode": "exact", "expect": {"serial#": "SB"}})
    assert st == 200 and out["default"]["mode"] == "exact", out
    st, out = admin.call("DELETE", "/bootenv/profiles/exact1")
    assert st == 409 and out["mappings"] == [B]
    st, out = op.call("GET", "/bootenv/profiles/exact1")   # (the page shows the names)
    assert out["used_by"] == [B] and out["used_by_names"] == [B[4:]], out
    st, out = op.call("GET", f"/mappings/{B}/bootenv/default")
    assert st == 200 and out["default"]["profile"] == "exact1" and out["diff"], out
    # an operator's expect can't replace the admin's identity keys
    st, out = op.call("POST", f"/mappings/{B}/bootenv/apply", {"expect": {"bootdelay": "2"}})
    assert st == 400 and "expect" in out["detail"], out
    st, out = admin.call("PUT", f"/mappings/{C}/bootenv/default",
                         {"profile": "exact1", "mode": "exact", "expect": {"serial#": "SX"}})
    assert st == 200
    st, out = op.call("POST", f"/mappings/{C}/bootenv/apply?wait=60",
                      {"expect": {"serial#": "SC"}})
    assert out["status"]["result"]["reason"] == "identity", out
    st, out = admin.call("DELETE", f"/mappings/{C}/bootenv/default")
    st, out = op.call("POST", f"/mappings/{B}/bootenv/apply?wait=60")
    res = done(st, out)
    assert res["mode"] == "exact" and "hostname" not in sims[B].stored, sims[B].stored
    assert sims[B].stored["serial#"] == "SB"
    st, out = op.call("GET", f"/mappings/{B}/bootenv/default")
    assert out["diff"] == [], out

    # ---- single variables
    st, out = op.call("PUT", f"/mappings/{A}/bootenv/bootcmd?wait=60",
                      {"value": "run a; bootm ${loadaddr}"})
    done(st, out)
    assert sims[A].stored["bootcmd"] == "run a; bootm ${loadaddr}"
    st, out = op.call("GET", f"/mappings/{A}/bootenv/bootcmd?wait=60")
    assert done(st, out)["value"] == "run a; bootm ${loadaddr}"
    st, out = op.call("GET", f"/mappings/{A}/bootenv/serial#?wait=60")
    assert done(st, out)["value"] == "SA"
    # (3.8.0 regression: .../bootenv/board is the variable named board, as in 3.7.2 — the
    # mapping's bootloader settings are /mappings/{id}/bootloader)
    st, out = op.call("PUT", f"/mappings/{A}/bootenv/board?wait=60", {"value": "lab-7"})
    assert done(st, out)["persistent"] and sims[A].stored["board"] == "lab-7", sims[A].stored
    st, out = op.call("GET", f"/mappings/{A}/bootenv/board?wait=60")
    assert done(st, out)["value"] == "lab-7", out
    st, out = op.call("DELETE", f"/mappings/{A}/bootenv/board?wait=60")
    done(st, out)
    assert "board" not in sims[A].stored and "board" not in sims[A].env, sims[A].stored
    st, out = op.call("GET", f"/mappings/{A}/bootenv/board?wait=60")
    assert done(st, out)["value"] is None, out
    st, out = op.call("PUT", f"/mappings/{A}/bootenv/vars/default?wait=60", {"value": "1"})
    done(st, out)
    assert sims[A].stored["default"] == "1"
    st, out = op.call("DELETE", f"/mappings/{A}/bootenv/vars/default?wait=60")
    done(st, out)
    assert "default" not in sims[A].stored
    st, out = op.call("PUT", f"/mappings/{A}/bootenv/serial%23", {"value": "x", "force": True})
    assert st == 403
    # names a command line would read: refused, no job
    jobs_before = len(r_jobs(a))
    for path in ("x;$evil", "x;saveenv", "-f"):
        st, out = op.call("GET", f"/mappings/{A}/bootenv/{path}?wait=5")
        assert st == 400 and out["error"] == "invalid", (path, st, out)
        st, out = op.call("PUT", f"/mappings/{A}/bootenv/vars/{path}", {"value": "ethaddr"})
        assert st == 400, (path, st, out)
    st, out = op.call("PUT", f"/mappings/{A}/bootenv/vars/x", {"value": "a\x03reboot"})
    assert st == 400, (st, out)
    assert len(r_jobs(a)) == jobs_before
    # the pages read a variable with a POST (no GET that starts a job)
    st, out = ui_op.call("POST", f"/mappings/{A}/bootenv/vars/bootcmd/read?wait=60", {})
    assert done(st, out)["value"] == "run a; bootm ${loadaddr}"
    st, h, text = a.call("GET", f"/api/mappings/{A}/bootenv/vars/bootcmd",
                         headers=ui_op.headers)
    assert st in (404, 405), st
    # an operator names only the mapping's default profile
    st, out = op.call("GET", f"/mappings/{A}/bootenv?profile=base")
    assert st == 403, (st, out)
    st, out = admin.call("GET", f"/mappings/{A}/bootenv?profile=nope")
    assert st == 400, (st, out)

    # ---- a reset by DTR pulse (the board booted past its bootloader): the mapping's board
    # settings (a profile's own reset, as 3.7 had it, is no longer used)
    sims[C].state = "kernel"
    dtr = {"timeout_s": 5, "reset": {"method": "dtr", "pulse_ms": 50},
           "autoboot": {"timeout_s": 10}}
    st, out = admin.call("POST", "/bootenv/profiles", {"name": "dtr", "vars": {"k": "v"},
                                                        "options": dtr})
    assert st == 201 and out["legacy_board"] is True, out
    st, out = op.call("POST", f"/mappings/{C}/bootenv/apply?wait=60",
                      {"profile": "dtr", "reset": True})
    assert out["status"]["result"]["reason"] == "no_answer", out
    assert "have no reset" in out["status"]["result"]["detail"], out
    st, out = admin.call("PUT", f"/mappings/{C}/bootloader", {"type": "uboot",
                                                                 "options": dtr})
    assert st == 200, out
    boots = sims[C].boots
    st, out = op.call("POST", f"/mappings/{C}/bootenv/apply?wait=60", {"profile": "dtr"})
    assert out["status"]["result"]["reason"] == "no_answer" and sims[C].boots == boots, out
    st, out = op.call("POST", f"/mappings/{C}/bootenv/apply?wait=60",
                      {"profile": "dtr", "reset": True})
    done(st, out)
    assert sims[C].stored["k"] == "v" and sims[C].boots > boots
    st, text = op.call("GET", f"/bootenv/jobs/{out['job']}/transcript")
    assert st == 200 and "DTR pulse" in text and "hunter2" not in text, text[:2000]
    # the pulse is in the line's traffic history, in the job's session, as an RFC 2217
    # client's line change would be
    evs = _line_events(a, C)
    sid = next(e.sid for e in evs if e.type == R.SESSION_OPEN
               and e.attrs.get("job") == out["job"])
    pulse = [(e.attrs.get("value"), e.attrs.get("user")) for e in evs
             if e.type == R.LINE_EVENT and e.sid == sid
             and e.attrs.get("what") == "serial-setting" and e.attrs.get("setting") == "dtr"]
    assert pulse == [(True, "api-token:robot"), (False, "api-token:robot")], pulse

    # ---- bulk with targets; the pages' calls
    st, out = ui_op.call("POST", "/bootenv/apply-bulk?wait=60", {
        "profile": "base", "targets": [{"mapping": A, "values": {"ip": "10.0.1.1"}},
                                       {"mapping": C, "values": {"ip": "10.0.1.3"}}]})
    assert st == 200 and out["bulk"]["counts"] == {"done": 2}, (st, out)
    assert sims[C].stored["ipaddr"] == "10.0.1.3"
    st, out = ui_op.call("GET", f"/bootenv/bulks/{out['bulk']['id']}")
    assert st == 200 and len(out["jobs"]) == 2
    st, out = op.call("POST", "/bootenv/apply-bulk", {"profile": "base", "targets": [
        {"mapping": A, "values": {"ip": "nope"}}]})
    assert st == 400 and out["rows"][0]["mapping"] == A, out

    # ---- jobs
    st, out = op.call("GET", f"/bootenv/jobs?mapping={A}")
    assert st == 200 and out["jobs"] and all(j["kind"] == "bootenv" for j in out["jobs"])
    jid = out["jobs"][0]["id"]
    st, out = op.call("GET", f"/bootenv/jobs/{jid}?transcript=5")
    assert st == 200 and len(out["transcript"]) <= 5
    st, out = op.call("POST", f"/bootenv/jobs/{jid}/stop")
    assert st == 200
    st, out = op.call("GET", "/bootenv/jobs/0000000000000000")
    assert st == 404
    log = audit(a)
    for action in ("api_bootenv_power_on_cancel", "api_bootenv_power_unreadable_ack",
                   "api_bootenv_profile_add", "api_bootenv_job_end", "bootenv_profile_add",
                   "api_bootenv_default_set", "bootenv_bulk"):
        assert action in log, action

    # ---- the Bootloader page's old address, Settings → Bootloader profiles (3.8.0) and the
    # console's button
    for c in (ui_op, ui_view, ui_admin):   # (a bookmark: to Settings, whatever the role)
        st, h, page = a.call("GET", "/bootenv", headers=c.headers)
        assert st == 303 and dict(h)["location"] == "/settings#bootloader-profiles", (st, h)
    st, h, page = a.call("GET", "/settings", headers=ui_op.headers)
    assert st == 200 and 'id="bootloader-profiles"' in page and "data-bootenv-i18n" in page
    assert "/static/bootenv.js?v=" in page and 'href="/bootenv"' not in page
    assert 'data-bootenv-settings data-admin="0"' in page and "data-be-new" not in page
    # (a preview: the badge, the note and the guide's section, in the page's language)
    assert "data-be-preview" in page and ">Preview<" in page, page[:2000]
    assert "validated on U-Boot in QEMU; real boards pending" in page
    assert "/blob/main/docs/user-guide/bootloader.md" in page
    st, h, page = a.call("GET", "/settings", headers={
        **ui_op.headers, "Cookie": ui_op.headers["Cookie"].replace("ser2net_lang=en",
                                                                    "ser2net_lang=tr")})
    assert ">Önizleme<" in page and "/blob/main/docs/tr/kilavuz/bootloader.md" in page, page[:2000]
    assert "Önyükleyici profilleri" in page
    st, h, page = a.call("GET", "/settings", headers=ui_view.headers)
    assert st == 200 and "bootloader-profiles" not in page and "bootenv.js" not in page
    assert "data-bootenv" not in page and "Bootloader" not in page
    st, h, page = a.call("GET", f"/api/mappings/{A}/console-view", headers=ui_op.headers)
    assert "data-bootenv-open" in page and 'id="bootenv-pane"' in page, page[:500]
    st, h, page = a.call("GET", "/settings", headers=ui_admin.headers)
    assert 'value="bootenv-apply"' in page
    assert 'data-bootenv-settings data-admin="1"' in page and "data-be-new" in page
    print("REST and pages: permissions, scope, profiles, pull, apply (file, default), "
          "variables, DTR reset, bulk, jobs, audit, the old page's address, Settings  OK")


if __name__ == "__main__":
    test_bootenv_rest()
    print("\nPASS: the bootloader environment through the REST API and the pages")
