"""The change history (issue #192): the configuration's versions, their differences and one
mapping or CAN bus restored from a version (ser2netweb/changes.py, routes/changes.py).

  * differences: per mapping, CAN bus and settings section, by id (a list of objects by
    its id, username or name); added / removed items with the settings that are not a new
    one's; a timed capture's end is no setting; a secret (password, key, token, hash, a
    webhook URL) never shows; who sees what: the mappings, the CAN buses and the port
    pools for every role, the other sections for admins (the others get their number);
    a backup an older release wrote differs only where a setting does (normalized);
  * the versions: live, default, the backups newest first, each with what changed and the
    audit records written within seconds of it (match_audit: the nearest backup, the newer
    of two as near; the live row's "(live)" records); a reload keeps what it applied in
    backups/;
  * restore: a live change (config.json is not written), checked as an edit (a port
    another mapping uses: refused, nothing changed), audited; a mapping deleted since comes
    back as new; passwords stay the current ones (none for one restored as new); a CAN bus
    needs an admin; unknown version or id: 404;
  * the REST API (feature change-history, openapi.json) and the page (/changes): every
    role sees its part, the restore buttons by role, Post/Redirect/Get, the links from
    Settings, the mapping form and a CAN bus's page, Turkish texts.
No sockets: the app runs in this process (tests/_asgi.py); the mappings stay disabled.

Run: python3 tests/config/test_change_history.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._asgi import App, cookies, header

from ser2netweb import changes, clock
from ser2netweb import config as config_module
from ser2netweb.config import AppConfig, ConfigStore
from ser2netweb.config import MappingConfig as MappingConfigT
from ser2netweb.config import PortPool
from ser2netweb.web.api import API_FEATURES, openapi_spec
from ser2netweb.web.auth import hash_password, hash_token
from ser2netweb.web.routes.changes import section_label

PW = "change-history-pass-1"
CSRF = "change-history-csrf"
VIEW_T, OP_T, ADMIN_T = "s2n_hist-view", "s2n_hist-op", "s2n_hist-admin"
A, B, C, BUS = "a00000000001", "b00000000001", "c00000000001", "d00000000001"
SECRETS = ("broker-secret", "bus-secret", "bind-secret", "smtp-secret", "hook-secret")


def token(tid: str, name: str, raw: str, role: str) -> dict:
    return {"id": tid, "name": name, "sha256": hash_token(raw), "role": role,
            "created": time.time(), "expires": 0}


def mapping(mid: str, name: str, port: int, **extra) -> dict:
    return {"id": mid, "name": name, "enabled": False, "serial": {"port": f"/dev/s2n-{mid}"},
            "network": {"bind_ip": "127.0.0.1", "port": port}, **extra}


def config(**extra) -> dict:
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    return {"users": users,
            "api_tokens": [token("00000000000000e1", "monitor", VIEW_T, "viewer"),
                           token("00000000000000e2", "robot", OP_T, "operator"),
                           token("00000000000000e3", "root", ADMIN_T, "admin")],
            "ldap": {"bind_dn": "cn=reader", "bind_password": "bind-secret"},
            # fixed port: both mappings are disabled (mapping()): they never listen
            "mappings": [mapping(A, "alpha", 45201,
                                 mqtt={"host": "broker", "password": "broker-secret"}),
                         mapping(B, "beta", 45202, serial={"port": "/dev/s2n-b",
                                                           "baudrate": 19200})],
            "can_buses": [{"id": BUS, "name": "lab", "enabled": False,
                           "adapter": {"backend": "sim", "channel": "s2n-hist"},
                           "bus": {"bitrate": 125000, "listen_only": True},
                           "mqtt": {"host": "broker", "password": "bus-secret"}}],
            **extra}


class Client:
    """REST calls with one token, or the web UI's with one session."""

    def __init__(self, a: App, token: str = "", user: str = "", lang: str = "en") -> None:
        self.a = a
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        else:
            st, h, _ = a.call("POST", "/login", headers={"Cookie": f"ser2net_csrf={CSRF}"},
                              fields={"username": user, "password": PW, "_csrf": CSRF})
            assert st == 303, (user, st)
            self.headers = {"Cookie": f"ser2net_csrf={CSRF}; ser2net_session="
                                      f"{cookies(h)['ser2net_session'][0]}",
                            "Accept-Language": lang}

    def call(self, method: str, path: str, body=None, fields=None, headers=None):
        """(status, JSON or text, response headers); a page without the <wbr> its long
        words get (softbreak)"""
        st, h, text = self.a.call(method, path, json_body=body, fields=fields,
                                  headers={**self.headers, **(headers or {})})
        try:
            return st, json.loads(text), h
        except ValueError:
            return st, text.replace("<wbr>", ""), h


def on_disk(a: App) -> dict:
    with open(a.state.store.path, encoding="utf-8") as fh:
        return json.load(fh)


def audit(a: App) -> str:
    try:
        with open(a.state.audit_path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def run(a: App, coro):
    return a.loop.run_until_complete(coro)


REAL_NOW, REAL_STAMP = config_module.now, clock.stamp
# A listing waits SUMMARY_WAIT_S (1 s) for what changed into each backup (worked out by a
# process); what is not done by then is pending and comes with a later listing
# (test_lazy_summaries checks that with waits of its own). The other tests here want it
# in the first listing, which a busy machine (run_all -j) can take longer than 1 s for.
changes.SUMMARY_WAIT_S = 60.0


def at(epoch: float | None) -> None:
    """Backups named for this time (config.now) and audit records written at it (clock.stamp),
    as the clock would; None: the clock's own time again."""
    if epoch is None:
        config_module.now, clock.stamp = REAL_NOW, REAL_STAMP
        return
    config_module.now = lambda: epoch
    clock.stamp = lambda t=None: REAL_STAMP(epoch if t is None else t)


# ---------------------------------------------------------------- differences
def test_diff() -> None:
    base = config(notifications={"smtp_password": "smtp-secret",
                                 "webhook_url": "https://x/hook-secret"},
                  pools=[{"name": "lab", "port": 45300}], secret_key="k" * 64,
                  instance_id="0123456789abcdef")
    old = changes.full(AppConfig.from_dict(json.loads(json.dumps(base))))
    cfg = AppConfig.from_dict(json.loads(json.dumps(base)))
    cfg.notifications.smtp_password = "smtp-secret2"
    cfg.notifications.webhook_url = "https://x/hook-secret2"
    cfg.pools[0].port = 45301
    cfg.mappings[0].network.port = 45211
    cfg.mappings[0].mqtt.password = "broker-secret2"
    cfg.mappings[0].options.trace_until = time.time() + 600   # (capture state: no setting)
    del cfg.mappings[1]
    cfg.mappings.append(AppConfig.from_dict({"mappings": [mapping(C, "gamma", 45203)]})
                        .mappings[0])
    cfg.can_buses[0].bus.bitrate = 250000
    cfg.ldap.bind_password = "bind-secret2"
    cfg.users[2].role = "operator"
    cfg.users[2].password_hash = hash_password("another-one-1")
    new = changes.full(cfg)

    d = changes.diff(old, new, "admin")
    text = json.dumps(d.to_json())
    assert not any(s in text for s in SECRETS), text
    assert [(m.id, m.change) for m in d.mappings] == [(A, "changed"), (C, "added"),
                                                       (B, "removed")], d.mappings
    alpha = {f.path: f for f in d.mappings[0].fields}
    assert set(alpha) == {"network.port", "mqtt.password"}, alpha
    assert (alpha["network.port"].old, alpha["network.port"].new) == (45201, 45211)
    assert alpha["mqtt.password"].secret and alpha["mqtt.password"].to_json() == {
        "path": "mqtt.password", "from": "********", "to": "********", "secret": True}
    gamma = {f.path: f.to_json() for f in d.mappings[1].fields}
    # an added one: what is not a new one's default, on its side only
    assert gamma["name"] == {"path": "name", "to": "gamma"} and \
        gamma["network.port"] == {"path": "network.port", "to": 45203} and \
        "network.mode" not in gamma and "id" not in gamma, gamma
    beta = {f.path: f.to_json() for f in d.mappings[2].fields}
    assert beta["serial.baudrate"] == {"path": "serial.baudrate", "from": 19200}, beta
    assert [(b.id, b.change, [(f.path, f.old, f.new) for f in b.fields]) for b in d.can_buses] \
        == [(BUS, "changed", [("bus.bitrate", 125000, 250000)])], d.can_buses
    sections = {s.section: {f.path: f.to_json() for f in s.fields} for s in d.settings}
    assert set(sections) == {"users", "ldap", "notifications", "pools"}, sections
    assert sections["users"] == {
        "users[view].password_hash": {"path": "users[view].password_hash", "from": "********",
                                      "to": "********", "secret": True},
        "users[view].role": {"path": "users[view].role", "from": "viewer",
                             "to": "operator"}}, sections["users"]
    assert sections["ldap"]["ldap.bind_password"]["secret"] and \
        sections["notifications"]["notifications.webhook_url"]["to"] == "********"
    assert sections["pools"] == {"pools[lab].port": {"path": "pools[lab].port",
                                                     "from": 45300, "to": 45301}}
    print("differences: per mapping (by id: changed, added and removed with what is not a "
          "default), CAN bus and settings section (lists by username / name); a capture's "
          "end is no setting; secrets only as ********  OK")

    for role in ("viewer", "operator"):
        d = changes.diff(old, new, role)
        assert [s.section for s in d.settings] == ["pools"] and d.hidden == 3, (role, d)
        assert len(d.mappings) == 3 and len(d.can_buses) == 1
    d = changes.diff(old, new, "viewer", mapping=A)
    assert [m.id for m in d.mappings] == [A] and not d.can_buses and not d.settings \
        and not d.hidden
    d = changes.diff(old, new, "admin", can_bus=BUS)
    assert not d.mappings and [b.id for b in d.can_buses] == [BUS] and not d.settings
    assert changes.diff(old, old).same and not changes.diff(old, new, "viewer").same
    print("differences: viewers and operators see the mappings, CAN buses and port pools "
          "(the other sections as a number), one item alone  OK")

    for name in ("password", "client_key_password", "tls_key_password", "bind_password",
                 "client_secret", "secret_key", "totp_secret", "password_hash",
                 "api_token_hash", "key", "previous_key", "sha256", "token", "webhook_url",
                 "smtp_password", "secret_access_key"):
        assert changes.secret_field(name), name
    for name in ("tls_key", "client_key", "tls_sha256", "api_token_role", "username",
                 "personal_tokens_enabled", "bind_dn", "port", "tls_fingerprint"):
        assert not changes.secret_field(name), name
    found = changes.fields({"dest": {"credentials": {"user": "a", "key": "x"}}},
                           {"dest": {"credentials": {"user": "b", "key": "y"}}})
    assert [f.to_json() for f in found] == [{"path": "dest.credentials", "from": "********",
                                            "to": "********", "secret": True}], found
    # the secrets restore keeps are every secret field of a mapping and a CAN bus
    from ser2netweb.can.config import CanBusConfig
    for kind, item, kept in ((changes.MAPPING, AppConfig.from_dict(config()).mappings[0],
                              changes.MAPPING_SECRETS),
                             (changes.CAN_BUS, CanBusConfig(), changes.CAN_SECRETS)):
        found = {f.path for f in changes.fields({}, item.to_dict()) if f.secret}
        assert found == {f"{s}.{k}" for s, k in kept}, (kind, found)
    print("secrets: what a field's name says; restore keeps every secret field of a mapping "
          "and a CAN bus  OK")

    # a backup an older release wrote: only real settings differ (fields it did not know
    # read as their defaults); what loading makes up is no difference
    raw = {"users": base["users"], "mappings": [
        {"id": A, "name": "alpha", "serial": {"port": "/dev/s2n-a"},
         "network": {"port": 45201}}]}
    now = AppConfig.from_dict(json.loads(json.dumps(raw)))
    now.mappings[0].serial.baudrate = 115200
    d = changes.diff(changes.normalized(json.loads(json.dumps(raw))), changes.full(now))
    assert [(m.id, [f.path for f in m.fields]) for m in d.mappings] == \
        [(A, ["serial.baudrate"])], d.mappings
    # (this node's identity and session key are no settings: never a difference)
    assert d.settings == [] and not d.hidden, d.settings
    for bad in ([], "x", {"mappings": "x"}):
        try:
            changes.normalized(bad)
        except changes.UnreadableVersion:
            continue
        raise AssertionError(bad)
    print("differences: a backup of an older release compares as this one reads it; one "
          "that is no configuration is unreadable  OK")

    # every field that looks like a secret is classified: masked, or a file name (L11)
    import dataclasses as dc
    from ser2netweb.can.config import CanBusConfig

    looks = ("key", "token", "secret", "pass", "hash", "credential")
    not_secret = {"api_token_role", "personal_tokens_enabled", "personal_token_idle_days",
                  "assistant_tokens", "assistant_tokens_enabled", "assistant_token_idle_days",
                  "tls_sha256", "api_tokens", "personal_tokens", "scoped_api_tokens", "tls_key", "client_key",
                  "unknown_keys"}   # (unknown_keys: in memory only)

    import typing

    def classes(hint, found):
        """The dataclasses a field's type names, through list[...], dict[..., X],
        Optional[...] / unions and tuples (N6)."""
        if isinstance(hint, type) and dc.is_dataclass(hint):
            found.add(hint)
            return
        for arg in typing.get_args(hint):
            classes(arg, found)

    def walk(cls, seen):
        if cls in seen:
            return
        seen.add(cls)
        hints = typing.get_type_hints(cls)
        for f in dc.fields(cls):
            yield f.name
            nested: set = set()
            classes(hints.get(f.name), nested)
            for sub in nested:
                yield from walk(sub, seen)
    seen: set = set()
    names = set(walk(AppConfig, seen)) | set(walk(MappingConfigT, seen)) | \
        set(walk(CanBusConfig, seen))
    from ser2netweb.can.config import AlertRule, E2eRule, PeriodicJob
    from ser2netweb.config import ModbusPoint
    assert {PortPool, ModbusPoint, PeriodicJob, E2eRule, AlertRule} <= seen, \
        "the walk reaches the dataclasses in lists and nested types"
    unclassified = sorted(n for n in names if any(w in n.lower() for w in looks)
                          and not changes.secret_field(n) and n not in not_secret)
    assert not unclassified, f"secret or not? {unclassified}"
    for name in ("api_key", "private_key", "signing_key", "access_key"):
        assert changes.secret_field(name), name
    print("secrets: every field that looks like one is masked or named a file  OK")

    # the same endpoint includes how the broker is trusted (N3): a version that checks it
    # less does not get the current password
    now = {"mqtt": {"host": "b", "port": 8883, "username": "u", "tls": True,
                    "tls_check_hostname": True, "ca_file": "", "password": "current"}}
    old = {"mqtt": dict(now["mqtt"], tls_check_hostname=False, ca_file="/etc/old-ca.pem",
                        password="old")}
    for kind in (changes.MAPPING, changes.CAN_BUS):
        values, missing = changes.secret_plan(kind, old, now)
        assert values[("mqtt", "password")] == "" and missing == [{
            "field": "mqtt.password", "reason": "endpoint",
            "differs": ["mqtt.tls_check_hostname", "mqtt.ca_file"]}], (kind, missing)
        values, missing = changes.secret_plan(kind, dict(old, mqtt=dict(now["mqtt"],
                                                                         password="old")), now)
        assert values[("mqtt", "password")] == "current" and not missing
    print("restore: the current password stays only with the same broker, user and TLS "
          "trust  OK")


def test_match_audit() -> None:
    d = tempfile.mkdtemp(prefix="s2n-hist-")
    try:
        path = os.path.join(d, "audit.log")
        t0 = 1_800_000_000.0

        def line(t: float, action: str, detail: str = "", user: str = "u") -> str:
            return "\t".join([clock.stamp(t), "10.0.0.1", action, detail, user])

        with open(path + ".1", "w", encoding="utf-8") as fh:   # an older file
            fh.write(line(t0 - 1, "early") + "\n")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join([
                line(t0 + 1, "first_save"),
                line(t0 + 100, "kept_and_saved"),          # two backups in that second
                line(t0 + 200, "mapping_save", "alpha (live)", "alice"),
                line(t0 + 300, "far_from_any"),
                line(t0 + 405, "late_record"),             # five seconds after one: still its
                # no change of the configuration: never a version's (L2)
                line(t0 + 401, "login"), line(t0 + 401, "backup_download"),
                line(t0 + 401, "audit_export"), line(t0 + 401, "login_failed"),
                line(t0 + 402, "mapping_save", "beta (live)", "carol"),
                line(t0 + 500, "can_bus_update", "lab (live)", "bob"),
                "garbage without tabs", ""]))
        # newest first, as versions() hands them: two in the second t0 + 100
        times = [t0 + 400, t0 + 100, t0 + 100, t0]
        found, lives = changes.match_audit(path, times, live_since=t0 + 150)
        acts = [[r["action"] for r in f] for f in found]
        assert acts == [["late_record"], ["kept_and_saved"], [], ["first_save", "early"]], acts
        assert [(r["action"], r["user"]) for r in lives] == [
            ("can_bus_update", "bob"), ("mapping_save", "carol"), ("mapping_save", "alice")], lives
        assert changes.match_audit(path, [], live_since=None) == ([], [])
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("audit records: each to the nearest backup within its seconds (the newer of two "
          "as near), older files read as far as needed; the live changes' records  OK")


# ---------------------------------------------------------------- the core, REST and pages
def test_versions_and_restore() -> None:
    try:
        with App(config()) as a:
            t0 = time.time()
            at(t0 - 7200)
            run(a, a.state.write_config())          # the start's config.json: backup 1
            view, op, admin = Client(a, VIEW_T), Client(a, OP_T), Client(a, ADMIN_T)
            at(t0 - 3600)
            first = a.state.store.backup_names()[0]
            # A moves to another port and is saved; B is deleted and the deletion saved
            st, out, _h = op.call("PATCH", f"/api/v1/mappings/{A}", {"network": {"port": 45211}})
            assert st == 200 and out["live_change"] == "changed", out
            st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/save-default")
            assert st == 200 and out["saved"], out
            at(t0 - 1800)
            st, out, _h = op.call("DELETE", f"/api/v1/mappings/{B}")
            st, out, _h = op.call("POST", f"/api/v1/mappings/{B}/save-default")
            assert st == 200 and out["saved"] and B not in json.dumps(on_disk(a)), out
            at(None)
            names = a.state.store.backup_names()
            assert len(names) == 3 and names[-1] == first, names

            st, out, _h = admin.call("GET", "/api/v1/config/versions")
            assert st == 200, out
            vs = out["versions"]
            assert [v["kind"] for v in vs] == ["live", "default", "backup", "backup", "backup"]
            assert [v["id"] for v in vs[2:]] == names and vs[2]["current"] and \
                vs[1]["previous"] == names[0] and vs[2]["previous"] == names[1], vs
            assert vs[0]["changes"]["mappings"] == [] and vs[1]["changes"] == {
                "mappings": [], "can_buses": [], "settings": [], "settings_hidden": 0}, vs[:2]
            assert vs[2]["changes"]["mappings"] == [{"id": B, "name": "beta",
                                                     "change": "removed"}], vs[2]
            assert vs[3]["changes"]["mappings"] == [{"id": A, "name": "alpha",
                                                     "change": "changed"}], vs[3]
            assert vs[4]["changes"] is None and vs[4]["previous"] is None
            # who wrote each, noted as it was written (not matched with the audit log)
            iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(t0 - 1800)))
            assert vs[2]["author"] == {
                "user": "api-token:robot", "via": "rest", "time": iso, "ip": "127.0.0.1",
                "what": f"POST /api/v1/mappings/{B}/save-default"} and vs[2]["who"] == [], vs[2]
            assert vs[3]["author"]["what"] == f"POST /api/v1/mappings/{A}/save-default"
            assert vs[4]["author"]["via"] == "system" and vs[4]["author"]["user"] == "", \
                "the start's save: ser2netweb itself"
            st, out, _h = op.call("GET", "/api/v1/config/versions")
            assert out["versions"][2]["author"] == {"user": "api-token:robot", "via": "rest",
                                                    "time": iso}, out["versions"][2]
            st, out, _h = view.call("GET", "/api/v1/config/versions")
            assert "who" not in out["versions"][2] and "author" not in out["versions"][2], \
                out["versions"][2]
            st, out, _h = view.call("GET", f"/api/v1/config/versions?mapping={A}")
            assert [v["id"] for v in out["versions"]] == ["live", "default", names[1],
                                                          names[2]], out
            assert view.call("GET", "/api/v1/config/versions?mapping=../x")[0] == 400
            print("versions: live, default, the backups newest first with what changed and "
                  "who (an operator without detail and address, a viewer none); one "
                  "mapping's  OK")

            # the differences from the start's version to what runs
            st, out, _h = view.call("GET", f"/api/v1/config/diff?from={first}")
            assert st == 200 and out["from"] == first and out["to"] == "live", out
            assert [(m["id"], m["change"]) for m in out["mappings"]] == [
                (A, "changed"), (B, "removed")] and out["settings"] == [] and \
                out["settings_hidden"] == 0, out
            assert {f["path"] for f in out["mappings"][0]["fields"]} == {"network.port"}
            assert not any(s in json.dumps(out) for s in SECRETS)
            for bad, code in ((f"from={first}&to=config-20000101T000000Z.json", 404),
                              ("from=nothing", 404), ("", 400),
                              (f"from={first}&can_bus=a/b", 400)):
                st, out, _h = view.call("GET", f"/api/v1/config/diff?{bad}")
                assert st == code, (bad, st, out)
            print("REST: GET /config/diff (to: live), secrets never; 404 and 400  OK")

            # restore: B, deleted since, comes back as new (live); its password is none
            disk_before = on_disk(a)
            a.state.config.get_mapping(A).mqtt.password = "broker-secret-now"
            for client, code in ((view, 403),):
                st, out, _h = client.call("POST", "/api/v1/config/restore",
                                          {"version": first, "mapping": B})
                assert st == code, (st, out)
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": B})
            assert st == 200 and out == {
                "kind": "mapping", "id": B, "name": "beta", "version": first, "as_new": True,
                "changed": True, "secrets_missing": [], "databases_left": [], "transmit_off": [],
                "bootloader": "none", "saved": False,
                "live_change": "added"}, out
            assert [m.id for m in a.state.config.mappings] == [A, B]
            assert a.state.config.get_mapping(B).serial.baudrate == 19200
            assert on_disk(a) == disk_before, "a restore writes nothing"
            assert f"\tapi_mapping_restore\tbeta from {changes.backup_time(first)} UTC as " \
                   "new (live)\tapi-token:robot\n" in audit(a), audit(a)[-400:]
            # A as it was: its port back, its current password kept
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["as_new"] is False and out["live_change"] == "changed"
            m = a.state.config.get_mapping(A)
            assert m.network.port == 45201 and m.mqtt.password == "broker-secret-now", m
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["changed"] is False, "the same again: nothing to do"
            st, out, _h = view.call("GET", "/api/v1/config/versions")
            assert out["versions"][0]["changes"]["mappings"] == [
                {"id": A, "name": "alpha", "change": "changed"},
                {"id": B, "name": "beta", "change": "added"}], out["versions"][0]
            st, out, _h = op.call("GET", "/api/v1/config/versions")
            assert [r["action"] for r in out["versions"][0]["who"]][:2] == [
                "api_mapping_restore", "api_mapping_restore"], out["versions"][0]
            print("restore: a mapping deleted since comes back as new, another as it was "
                  "with its current password, live (config.json unchanged), audited; the "
                  "live row lists them  OK")

            # checked as an edit: A's old port is taken by another mapping now
            st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/revert")
            st, made, _h = op.call("POST", "/api/v1/mappings", mapping("x", "taker", 45201))
            assert st == 201, made
            before = [m.to_dict() for m in a.state.config.mappings]
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 400 and out["error"] == "validation" and "45201" in out["detail"], out
            assert [m.to_dict() for m in a.state.config.mappings] == before
            # deleted live but still in the default: its secrets are the default's (M1), so
            # a Save as default after it keeps the password
            op.call("DELETE", f"/api/v1/mappings/{made['id']}")
            op.call("DELETE", f"/api/v1/mappings/{A}")
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["as_new"] is False and out["secrets_missing"] == [], out
            assert a.state.config.get_mapping(A).mqtt.password == "broker-secret"
            st, out, _h = op.call("POST", f"/api/v1/mappings/{A}/save-default")
            assert on_disk(a)["mappings"][0]["mqtt"]["password"] == "broker-secret", \
                "Save as default after the restore keeps the password"
            # deleted for good (live and default): restored as new, no password from the
            # version, and the answer says which field to fill in
            op.call("DELETE", f"/api/v1/mappings/{A}")
            op.call("POST", f"/api/v1/mappings/{A}/save-default")
            assert a.state.saved.get_mapping(A) is None
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["as_new"] and out["secrets_missing"] == [
                {"field": "mqtt.password", "reason": "none"}], out
            assert a.state.config.get_mapping(A).mqtt.password == ""
            assert [m.id for m in a.state.config.mappings][:2] == [A, B]
            # another broker now: the current password is not carried to the version's (M2)
            m = a.state.config.get_mapping(A)
            m.mqtt.host, m.mqtt.password = "new-broker.internal", "new-pass"
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["secrets_missing"] == [
                {"field": "mqtt.password", "reason": "endpoint",
                 "differs": ["mqtt.host"]}], out
            m = a.state.config.get_mapping(A)
            assert m.mqtt.host == "broker" and m.mqtt.password == "", m.mqtt
            # the same broker: the current one stays
            m.mqtt.password = "kept-pass"
            m.serial.baudrate = 1200
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": A})
            assert st == 200 and out["secrets_missing"] == [] and a.state.config.get_mapping(
                A).mqtt.password == "kept-pass", out
            # running or not stays as it is live (L7): the version had B stopped, it runs now
            # (whether it really starts does not matter here: its device does not exist)
            a.state.config.get_mapping(B).enabled = True
            a.state.config.get_mapping(B).serial.baudrate = 2400
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "mapping": B})
            assert st == 200 and a.state.config.get_mapping(B).serial.baudrate == 19200 and \
                a.state.config.get_mapping(B).enabled is True, out
            print("restore: refused as an edit is (nothing changed); deleted live, its secrets "
                  "come from the default; restored as new, none, named in secrets_missing; "
                  "another broker gets no password; running or stopped stays live  OK")

            # a CAN bus: an admin's
            a.state.config.can_buses[0].bus.bitrate = 500000
            st, out, _h = op.call("POST", "/api/v1/config/restore",
                                  {"version": first, "can_bus": BUS})
            assert st == 403, out
            st, out, _h = admin.call("POST", "/api/v1/config/restore",
                                     {"version": first, "can_bus": BUS})
            assert st == 200 and out["kind"] == "can_bus" and out["changed"], out
            assert a.state.config.can_buses[0].bus.bitrate == 125000 and \
                a.state.config.can_buses[0].mqtt.password == "bus-secret"
            for body, code in (({"version": first, "mapping": C}, 404),
                               ({"version": "config-20000101T000000Z.json", "mapping": A}, 404),
                               ({"version": first}, 400),
                               ({"version": first, "mapping": A, "can_bus": BUS}, 400),
                               ({"version": first, "mapping": A, "x": 1}, 400),
                               ({"version": first, "mapping": 5}, 400)):
                st, out, _h = admin.call("POST", "/api/v1/config/restore", body)
                assert st == code, (body, st, out)
            print("restore: a CAN bus takes an admin token; 404 for an unknown version or id, "
                  "400 for a bad body  OK")

            # the REST API's description and features
            spec = openapi_spec(None)
            for path in ("/config/versions", "/config/diff", "/config/restore"):
                assert path in spec["paths"], path
            assert "change-history" in API_FEATURES
            st, info, _h = view.call("GET", "/api/v1/info")
            assert "change-history" in info["features"], info
            print("REST: openapi.json describes the calls, /info has change-history  OK")
    finally:
        at(None)


def test_pages() -> None:
    try:
        with App(config()) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            at(None)
            # a saved change of B and of the LDAP settings
            async def change() -> None:
                async with a.state.edit_config():
                    a.state.config.get_mapping(B).serial.baudrate = 38400
                    a.state.config.ldap.bind_dn = "cn=other"
                    a.state.config.pools = [PortPool(name="lab", port=45371)]
                await asyncio.sleep(0)
            run(a, change())
            from ser2netweb import live
            run(a, live.save_default(a.state, mappings=[B], user="op"))
            admin, op, view = Client(a, user="admin"), Client(a, user="op"), Client(a, user="view")

            st, page, _h = view.call("GET", "/changes")
            assert st == 200 and "Change history" in page and "changes-versions" in page
            assert "<th>Who</th>" not in page and "Only admins see the settings" in page
            # (a viewer: which settings differ, not their values, as the web UI shows a
            # mapping's settings to operators only)
            st, page, _h = view.call("GET", f"/changes?a={first}&b=live")
            assert st == 200 and "beta" in page and "serial.baudrate" in page and \
                "38400" not in page and "Viewers see which settings differ" in page and \
                "pools[lab]" in page and "45371" not in page and \
                "ldap.bind_dn" not in page and "1 more settings section differs" in page and \
                "/changes/restore" not in page
            assert not any(s in page for s in SECRETS)
            st, page, _h = op.call("GET", f"/changes?a={first}&b=live")
            assert "<th>Who</th>" in page and 'value="mapping"' in page and "38400" in page \
                and 'value="can_bus"' not in page and "ldap.bind_dn" not in page, page[-3000:]
            # told before a restore: A's broker is another one now, so its password would
            # stay empty (M2)
            a.state.config.get_mapping(A).mqtt.host = "elsewhere"
            st, page, _h = op.call("GET", f"/changes?a={first}&b=live")
            assert "Restored, these secret fields stay empty and must be filled in: " \
                   "mqtt.password (the version uses another endpoint: mqtt.host)." in page
            a.state.config.get_mapping(A).mqtt.host = "broker"
            st, page, _h = admin.call("GET", f"/changes?a={first}&b=live")
            assert "ldap.bind_dn" in page and "cn=other" in page and "LDAP" in page
            assert not any(s in page for s in SECRETS)
            st, page, _h = admin.call("GET", "/changes?a=nothing")
            assert st == 200 and "No such version" in page
            # a change through the web UI: its author is the account, the way the web UI
            st, _out, _h = admin.call("POST", "/settings/retention", fields={
                "_csrf": CSRF, "trace_max_age_days": "6", "log_max_age_days": "0"})
            assert st == 303, st
            st, page, _h = admin.call("GET", "/changes")
            assert "<span>admin</span> · <span>web UI</span>" in page and \
                "POST /settings/retention" in page, page[-4000:]
            st, page, _h = op.call("GET", "/changes")
            assert "<span>admin</span> · <span>web UI</span>" in page and \
                "POST /settings/retention" not in page
            st, page, _h = view.call("GET", "/changes")
            assert "web UI" not in page
            print("page: every role sees its part (viewer: no who, no settings, no restore; "
                  "operator: mappings' restore; admin: the settings)  OK")

            # restore through the page: Post/Redirect/Get
            st, out, h = op.call("POST", "/changes/restore", fields={
                "_csrf": CSRF, "version": first, "kind": "mapping", "id": B, "a": first,
                "b": "live"})
            assert st == 303 and header(h, "location").endswith(
                f"/changes?a={first}&b=live"), (st, h)
            assert a.state.config.get_mapping(B).serial.baudrate == 19200
            st, page, _h = op.call("GET", f"/changes?a={first}&b=live")
            assert "Mapping “beta” is back as it was in the version of" in page and \
                "This is a live change" in page, page[:3000]
            assert f"\tmapping_restore\tbeta from {changes.backup_time(first)} UTC " \
                   "(live)\top\n" in audit(a)
            st, out, _h = op.call("POST", "/changes/restore", fields={
                "_csrf": CSRF, "version": first, "kind": "can_bus", "id": BUS})
            assert st == 403, (st, out)
            st, out, _h = op.call("POST", "/changes/restore", fields={
                "version": first, "kind": "mapping", "id": B})
            assert st == 403 and "CSRF" in out, (st, out)
            st, page, _h = op.call("POST", "/changes/restore", fields={
                "_csrf": CSRF, "version": first, "kind": "mapping", "id": C})
            assert st == 400 and "This version has no such mapping." in page
            st, out, _h = view.call("POST", "/changes/restore", fields={
                "_csrf": CSRF, "version": first, "kind": "mapping", "id": B})
            assert st == 403, (st, out)
            st, out, h = admin.call("POST", "/changes/restore", fields={
                "_csrf": CSRF, "version": first, "kind": "can_bus", "id": BUS,
                "can_bus": BUS})
            assert st == 303 and header(h, "location").endswith(f"/changes?can_bus={BUS}"), h
            # "as new" is told from what there is now, also between two versions (L12)
            newest = a.state.store.backup_names()[0]
            st, page, _h = op.call("GET", f"/changes?a={first}&b={newest}")
            assert "Restore as it was (as new)" not in page
            run(a, live.save_default(a.state, mappings=[]))
            async def gone() -> None:
                async with a.state.edit_config():
                    a.state.config.mappings.remove(a.state.config.get_mapping(B))
            run(a, gone())
            run(a, live.save_default(a.state, mappings=[B]))
            st, page, _h = op.call("GET", f"/changes?a={first}&b={newest}")
            assert "Restore as it was (as new)" in page, page[-3000:]
            print("page: restore by Post/Redirect/Get with its notice and audit record; a CAN "
                  "bus an admin's; CSRF; an id the version lacks; as new told from what there "
                  "is now  OK")

            # one item's history and the links to it
            st, page, _h = op.call("GET", f"/changes?mapping={A}")
            assert st == 200 and "mapping “alpha”" in page and first in page
            st, page, _h = op.call("GET", "/settings")
            assert 'id="change-history"' in page and "/changes" in page
            st, page, _h = view.call("GET", "/settings")
            assert 'id="change-history"' in page
            st, form, _h = op.call("GET", f"/api/mappings/{A}/form")
            assert st == 200 and f"/changes?mapping={A}" in form and 'id="form-history"' in form
            st, page, _h = view.call("GET", f"/can/{BUS}")
            assert st == 200 and f"/changes?can_bus={BUS}" in page
            tr = Client(a, user="op", lang="tr")
            st, page, _h = tr.call("GET", f"/changes?a={first}&b=live")
            assert st == 200 and "Değişiklik geçmişi" in page and "Sürümler" in page, page[:2000]
            print("page: one mapping's history; linked from Settings, the mapping form and a "
                  "CAN bus's page; Turkish  OK")
    finally:
        at(None)


def test_reload_keeps_a_version() -> None:
    """A reload of config.json edited by hand keeps what it applied in backups/ (so the
    change history has it, with the reload's audit record)."""
    from ser2netweb import reload
    try:
        with App(config()) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            at(None)
            doc = on_disk(a)
            doc["mappings"][1]["name"] = "beta-by-hand"
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            ok, text = run(a, reload.reload_config(a.state, "SIGHUP"))
            assert ok, text
            names = a.state.store.backup_names()
            assert len(names) == 2 and json.loads(a.state.store.read_backup(names[0]))[
                "mappings"][1]["name"] == "beta-by-hand", names
            vs = run(a, changes.versions(a.state, "admin"))
            assert vs[2].changes is not None and vs[2].changes.mappings == [
                (B, "beta-by-hand", "changed")] and vs[2].author is not None and \
                vs[2].author["via"] == "signal" and vs[2].who == [], vs[2]
            # the same file again: no second copy; the command line's reload is the CLI's
            assert run(a, reload.reload_config(a.state, "command line", user="(command line)"))[0]
            assert a.state.store.backup_names() == names
            doc["mappings"][1]["name"] = "beta-again"
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            assert run(a, reload.reload_config(a.state, "command line",
                                               user="(command line)"))[0]
            top = a.state.store.backup_names()[0]
            assert a.state.store.authors()[top]["via"] == "cli" and \
                a.state.store.authors()[top]["user"] == "(command line)"
            ConfigStore(a.state.store.path)   # (still a valid store)
            print("reload: the file it applied is a version (once), its author SIGHUP or the "
                  "command line  OK")
    finally:
        at(None)


def test_capture_keeps_the_version_time() -> None:
    """A timed capture's end (a save without a backup of its own) updates the newest backup
    under its time, so the version stays matched with the change that made it."""
    try:
        with App(config()) as a:
            t0 = time.time()
            at(t0 - 7200)
            run(a, a.state.write_config())
            at(t0 - 3600)

            async def change() -> None:
                async with a.state.edit_config():
                    a.state.config.session_timeout_s = 3600
                a.state.audit("127.0.0.1", "session_timeout", "3600", user="admin")
            run(a, change())
            changed = a.state.store.backup_names()[0]
            at(t0 - 60)

            async def capture() -> None:
                async with a.state.edit_config(backup=False):
                    for layer in (a.state.config, a.state.saved):
                        layer.mappings[0].options.trace_until = t0 + 600
                a.state.audit("127.0.0.1", "trace_capture_start", "alpha", user="op")
            run(a, capture())
            names = a.state.store.backup_names()
            assert len(names) == 2 and names[0] == changed.replace(".json", "-2.json"), names
            assert json.loads(a.state.store.read_backup(names[0]))["mappings"][0][
                "options"]["trace_until"] == t0 + 600, "the newest is what config.json holds"
            at(None)
            vs = run(a, changes.versions(a.state, "admin"))
            assert vs[2].author is not None and vs[2].author["time"] == t0 - 3600 and \
                vs[2].author["via"] == "system" and \
                vs[2].changes is not None and vs[2].changes.settings == ["general"], vs[2]
            # a version from before authors were noted: who it was, from the audit log
            os.remove(os.path.join(a.state.store.backup_dir, config_module.AUTHORS_FILE))
            vs = run(a, changes.versions(a.state, "admin"))
            assert vs[2].author is None and \
                [r["action"] for r in vs[2].who] == ["session_timeout"], vs[2]
            print("a capture's end: the newest backup keeps its time and author; without an "
                  "author noted, the audit records near its time  OK")
    finally:
        at(None)


def test_store_authors() -> None:
    """ConfigStore notes who wrote each backup as it writes it (backups/authors.json): the
    author given, the outside edit a save replaced as "file", the author kept when a save
    without a backup of its own takes the newest one's place; only the backups there are."""
    d = tempfile.mkdtemp(prefix="s2n-hist-store-")
    try:
        at(1_800_000_000.0)
        store = ConfigStore(os.path.join(d, "config.json"))
        cfg = AppConfig.from_dict({"mappings": [mapping(A, "alpha", 45201)]})
        store.save(cfg, author={"user": "alice", "via": "web", "ip": "10.0.0.5",
                                "what": "POST /settings/x", "extra": "dropped"})
        first = store.backup_names()[0]
        assert store.authors() == {first: {"user": "alice", "via": "web", "ip": "10.0.0.5",
                                           "what": "POST /settings/x",
                                           "time": 1_800_000_000.0}}, store.authors()
        at(1_800_000_100.0)
        with open(store.path, "r+", encoding="utf-8") as fh:   # edited by hand meanwhile
            doc = json.load(fh)
            doc["session_timeout_s"] = 7200
            fh.seek(0)
            fh.truncate()
            json.dump(doc, fh)
        cfg.session_timeout_s = 3600
        store.save(cfg, author={"user": "bob", "via": "rest", "ip": "", "what": ""})
        names = store.backup_names()
        authors = store.authors()
        assert len(names) == 3 and authors[names[1]]["via"] == "file" and \
            authors[names[0]]["user"] == "bob", (names, authors)
        at(1_800_000_200.0)
        cfg.mappings[0].options.trace_until = 1_800_000_800.0
        store.save(cfg, backup=False, author={"user": "carol", "via": "web"})
        names = store.backup_names()
        assert store.authors()[names[0]]["user"] == "bob", "the change it was stays its own"
        store.save(cfg)   # (the same: nothing noted, nothing written)
        store.delete_backup(names[-1])
        cfg.session_timeout_s = 1800
        store.save(cfg, author={"user": "dave", "via": "cli"})
        with open(os.path.join(store.backup_dir, config_module.AUTHORS_FILE),
                  encoding="utf-8") as fh:
            kept = json.load(fh)
        assert set(kept) == set(store.backup_names()), (kept, store.backup_names())
        store.save(cfg, author=None)
        print("store: each backup's author noted as it is written, an outside edit as "
              "\"file\", kept through a capture's save, only for the backups there are  OK")

        # a save without a backup of its own that also writes something else (kept in
        # memory after a failed write) is a version of its own, under its author (L6)
        at(1_800_000_300.0)
        cfg.mappings[0].options.trace_until = 0.0
        cfg.session_timeout_s = 900
        store.save(cfg, backup=False, author={"user": "erin", "via": "web"})
        top = store.backup_names()[0]
        assert store.authors()[top]["user"] == "erin" and not top.endswith("-2.json"), top
        # erasing an account takes the notes of what it wrote too, its tokens' (M3)
        at(1_800_000_400.0)
        cfg.session_timeout_s = 901
        store.save(cfg, author={"user": "erin (token:laptop)", "via": "rest"})
        # ... through another cluster node, in another letter case (an LDAP name typed so),
        # and named in another one's request (N5)
        for k, author in enumerate(({"user": "cluster-peer:node-b/erin", "via": "cluster"},
                                    {"user": "Erin", "via": "web"},
                                    {"user": "admin", "via": "web",
                                     "what": "POST /settings/users/erin/delete"})):
            at(1_800_000_410.0 + k)
            cfg.session_timeout_s = 902 + k
            store.save(cfg, author=author)
        assert sum("erin" in v.get("user", "").casefold() for v in store.authors().values()) == 4
        store.remove_account("erin")
        assert not any("erin" in v.get("user", "").casefold()
                       for v in store.authors().values()), store.authors()
        assert [v["what"] for v in store.authors().values() if v.get("user") == "admin"] == [
            "POST /settings/users/…/delete"], store.authors()
        # a name with "/" through another node: NODE ends at the first "/" (R5)
        for k, user in enumerate(("cluster-peer:node-b/ops/alice", "cluster-peer:node-b/alice")):
            at(1_800_000_450.0 + k)
            cfg.session_timeout_s = 950 + k
            store.save(cfg, author={"user": user, "via": "cluster"})
        assert store.remove_author("ops/alice") == 1
        assert [v["user"] for v in store.authors().values() if "alice" in v.get("user", "")] == [
            "cluster-peer:node-b/alice"], store.authors()
        assert store.remove_author("alice") == 1 and not any(
            "alice" in v.get("user", "") for v in store.authors().values())
        # age-pruned backups take their notes with them at once (L1)
        for i in range(4):
            at(1_800_000_500.0 + i)
            cfg.session_timeout_s = 1000 + i
            store.save(cfg, author={"user": "gina", "via": "web"})
        gone = store.prune_backups(0, 1_800_100_000.0)
        assert gone and set(store._read_authors()) <= set(store.backup_names()), \
            (gone, store._read_authors())
        # a version kept by text (a reload's), and one written again after every backup
        # was deleted, both with their author (L4, L5)
        store.backup_current({"user": "", "via": "signal"}, text=json.dumps({"x": 1}))
        assert json.loads(store.read_backup(store.backup_names()[0])) == {"x": 1}
        store.delete_backups()
        assert os.listdir(store.backup_dir) == [], os.listdir(store.backup_dir)
        store.save(cfg, author={"user": "frank", "via": "web"})
        assert store.authors()[store.backup_names()[0]]["user"] == "frank"
        print("store: a capture's save that writes more is a version of its own; erasing an "
              "account, pruning and deleting take the authors' notes too  OK")
    finally:
        at(None)
        shutil.rmtree(d, ignore_errors=True)


def test_versions_without_ids() -> None:
    """A config.json edited by hand with a mapping that has no id (H1): the start and a
    reload give it the id every reading of that text gives it, so its version names it alike
    at every parse - no deleted-and-added mapping, and a restore from that version finds
    it."""
    from ser2netweb import reload
    # derived from the item itself: two alike told apart by their order, the same after an
    # edit elsewhere, never another item's id; an id of another type is from_dict's to derive
    def ids(items):
        doc = {"mappings": items}
        config_module.fill_missing_ids(doc)
        return [m["id"] for m in doc["mappings"]]
    twins = [{"name": "t"}, {"name": "t"}, {"name": "u", "id": ["odd"]}]
    first_ids = ids(json.loads(json.dumps(twins)))
    assert first_ids[0] != first_ids[1] and first_ids[2] == ["odd"], first_ids
    edited = json.loads(json.dumps(twins))
    edited.insert(0, {"id": "zz", "name": "other"})
    assert ids(edited)[1:3] == first_ids[:2]
    clash = [{"id": first_ids[0], "name": "x"}, {"name": "t"}]
    assert len(set(ids(clash))) == 2
    # R2: same-named items on other ports have ids of their own: deleting the first leaves
    # the second's id as it was (never shifted onto the deleted one); one whose id another
    # item takes (a saved derived id) keeps its own when that one goes
    def twin(port, net):
        return {"name": "twin", "serial": {"port": port}, "network": {"port": net}}
    pair = ids([twin("/dev/t1", 1), twin("/dev/t2", 2)])
    assert pair[0] != pair[1] and ids([twin("/dev/t2", 2)]) == [pair[1]], pair
    saved = ids([twin("/dev/t1", 1)])[0]
    both = ids([{**twin("/dev/t1", 1), "id": saved}, twin("/dev/t2", 2)])
    assert both[1] == ids([twin("/dev/t2", 2)])[0] == pair[1], (both, pair)
    buses = {"can_buses": [{"name": "lab", "adapter": {"backend": "sim", "channel": "a"}},
                           {"name": "lab", "adapter": {"backend": "sim", "channel": "b"}}]}
    config_module.fill_missing_ids(buses)
    alone = {"can_buses": [{"name": "lab", "adapter": {"backend": "sim", "channel": "b"}}]}
    config_module.fill_missing_ids(alone)
    assert alone["can_buses"][0]["id"] == buses["can_buses"][1]["id"], (alone, buses)
    # R3: a CAN bus's periodic frames and alert rules without an id: the same ids at every
    # reading, also after an edit or a deletion of another entry; twins told apart
    from ser2netweb.can.config import CanBusConfig

    def entry_ids(periodic, rules):
        bus = CanBusConfig.from_dict({"id": BUS, "name": "x", "tx": {"periodic": periodic},
                                      "alerts": {"rules": rules}})
        return [j.id for j in bus.tx.periodic], [r.id for r in bus.alerts.rules]
    frames = [{"can_id": "123", "data": "01", "period_ms": 100},
              {"can_id": "124", "data": "02", "period_ms": 100},
              {"can_id": "124", "data": "02", "period_ms": 100}]
    rules = [{"name": "hot", "kind": "signal"}, {"name": "cold", "kind": "signal"}]
    p1, r1 = entry_ids(frames, rules)
    assert (p1, r1) == entry_ids(frames, rules) and len(set(p1)) == 3, (p1, r1)
    p2, r2 = entry_ids([{**frames[0], "data": "FF"}, *frames[1:]], rules[1:])
    assert p2[1:] == p1[1:] and r2 == r1[1:], (p1, p2, r1, r2)
    print("derived ids: same-named items on other ports and id-less periodic frames / "
          "alert rules keep their ids when others change or go  OK")
    try:
        with App(config()) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            at(None)
            doc = on_disk(a)
            doc["mappings"].append({"name": "by-hand", "enabled": False,
                                    "serial": {"port": "/dev/s2n-hand"},
                                    "network": {"bind_ip": "127.0.0.1", "port": 45209}})
            text = json.dumps(doc)
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                fh.write(text)
            # the start reads it alike (ConfigStore.load), each time
            ids = [ConfigStore(a.state.store.path).load().mappings[-1].id for _i in range(2)]
            assert ids[0] == ids[1], ids
            ok, why = run(a, reload.reload_config(a.state, "SIGHUP"))
            assert ok, why
            live_id = a.state.config.mappings[-1].id
            assert live_id == ids[0], (live_id, ids)
            newest = a.state.store.backup_names()[0]
            for _i in range(2):   # (the same at every parse)
                d = run(a, changes.compare(a.state, newest, "live", "admin"))
                assert d.same, d.to_json()
            vs = run(a, changes.versions(a.state, "admin"))
            assert vs[1].changes is not None and vs[1].changes.mappings == [], vs[1]
            # a restore from that version finds it (here: as it is, nothing to do)
            done = run(a, changes.restore(a.state, newest, changes.MAPPING, live_id))
            assert done.changed is False and done.as_new is False, done
            # an unrelated edit of the file keeps its id (N1): derived from itself
            doc["mappings"][1]["serial"]["baudrate"] = 57600
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(doc))
            ok, why = run(a, reload.reload_config(a.state, "SIGHUP"))
            assert ok and "by-hand" not in why, why
            assert a.state.config.mappings[-1].id == live_id
            vs = run(a, changes.versions(a.state, "admin"))
            assert vs[2].changes is not None and vs[2].changes.mappings == [
                (B, "beta", "changed")], vs[2].changes
            # a whole backup restored (Settings) names it alike
            admin = Client(a, user="admin")
            st, _out, _h = admin.call("POST", "/settings/backups/restore", fields={
                "_csrf": CSRF, "name": newest})
            assert st in (200, 303), st
            assert a.state.config.mappings[-1].id == live_id
            d = run(a, changes.compare(a.state, newest, "live", "admin"))
            assert d.same, d.to_json()
            print("versions: a mapping without an id gets the same id at the start, a reload, "
                  "a whole backup restored and every reading of its version, also after edits "
                  "of the rest of the file; no phantom difference; restorable  OK")
    finally:
        at(None)


def test_list_agrees_with_diff() -> None:
    """A hand edit that keeps written_by and changes nothing that counts (a default value
    left out, an empty list added): the versions list says nothing changed, as the
    difference does (N2); a backup nothing can read shows as unreadable, and the list still
    answers (N4)."""
    from ser2netweb import reload
    try:
        with App(config()) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            at(None)
            doc = on_disk(a)
            doc["mappings"][1]["options"].pop("banner", None)
            doc["pools"] = []
            with open(a.state.store.path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            ok, why = run(a, reload.reload_config(a.state, "SIGHUP"))
            assert ok, why
            names = a.state.store.backup_names()
            assert len(names) == 2, names
            d = run(a, changes.compare(a.state, names[1], names[0], "admin"))
            assert d.same, d.to_json()
            view = Client(a, VIEW_T)
            st, out, _h = view.call("GET", "/api/v1/config/versions")
            assert st == 200 and out["versions"][2]["changes"] == {
                "mappings": [], "can_buses": [], "settings": [], "settings_hidden": 0}, \
                out["versions"][2]
            st, out, _h = view.call("GET", f"/api/v1/config/versions?mapping={B}")
            assert [v["id"] for v in out["versions"]] == ["live", "default", names[1]], out
            # a backup cut short, and one nested beyond reason (json and from_dict may give up:
            # RecursionError): the list still answers, the first shows as unreadable
            folder = a.state.store.backup_dir
            with open(os.path.join(folder, "config-20200101T000000Z.json"), "w",
                      encoding="utf-8") as fh:
                fh.write('{"mappings": [{"id": "x1"')
            with open(os.path.join(folder, "config-20200101T000001Z.json"), "w",
                      encoding="utf-8") as fh:
                fh.write('{"extra_notes": ' + '{"k": ' * 3000 + "{}" + "}" * 3000 + "}")
            for client in (view, Client(a, ADMIN_T)):
                st, out, _h = client.call("GET", "/api/v1/config/versions")
                assert st == 200, (st, out)
                vers = {v["id"]: v for v in out["versions"]}
                assert vers["config-20200101T000000Z.json"]["readable"] is False, vers
            st, out, _h = view.call("GET", "/api/v1/config/diff?from=config-20200101T000000Z.json")
            assert st == 409 and out["error"] == "unreadable", (st, out)
            st, page, _h = Client(a, user="view").call("GET", "/changes")
            assert st == 200 and "This backup can’t be read as a configuration." in page
            print("versions: the list's summary is the difference's; a backup nothing can "
                  "read shows so, never a failed list  OK")
    finally:
        at(None)


def test_can_restore_sends_nothing() -> None:
    """A CAN bus restored from a version never starts sending by itself (N7): a periodic
    frame on in the version that doesn't run now, the rest-bus simulation's start with the
    bus and transmission (off now) come back off; the page says so before."""
    bus = {"id": BUS, "name": "lab", "enabled": False,
           "adapter": {"backend": "sim", "channel": "s2n-hist"},
           "bus": {"bitrate": 125000, "listen_only": False},
           "tx": {"enabled": True, "periodic": [{"id": "p1", "can_id": "123", "data": "01",
                                                  "period_ms": 100, "enabled": True}]},
           "signals": {"autostart": True}}
    try:
        with App(config(can_buses=[bus])) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            at(None)
            live_bus = a.state.config.get_can_bus(BUS)
            live_bus.tx.enabled = False
            live_bus.tx.periodic = []
            live_bus.signals.autostart = False
            admin = Client(a, user="admin")
            st, page, _h = admin.call("GET", f"/changes?a={first}&b=live&can_bus={BUS}")
            assert "it sends nothing by itself: these come back off until someone starts " \
                   "them on its page: tx.periodic[p1] (0x123), signals.autostart, tx.enabled." in page, \
                page[-3000:]
            st, out, _h = Client(a, ADMIN_T).call("POST", "/api/v1/config/restore",
                                                  {"version": first, "can_bus": BUS})
            assert st == 200 and out["transmit_off"] == [
                "tx.periodic[p1] (0x123)", "signals.autostart", "tx.enabled"], out
            b = a.state.config.get_can_bus(BUS)
            assert len(b.tx.periodic) == 1 and b.tx.periodic[0].enabled is False and \
                b.signals.autostart is False and b.tx.enabled is False, b.tx
            print("restore: a CAN bus comes back sending nothing by itself (periodic frames, "
                  "the rest-bus start, transmission), said before and after  OK")
    finally:
        at(None)


def _sim_bus(channel: str, *, listen_only: bool = False, can_id: str = "123") -> dict:
    return {"id": BUS, "name": "lab", "enabled": True,
            "adapter": {"backend": "sim", "channel": channel},
            "bus": {"bitrate": 125000, "listen_only": listen_only},
            "tx": {"enabled": True, "periodic": [{"id": "p1", "can_id": can_id, "data": "01",
                                                  "period_ms": 100, "enabled": True}]}}


def _sent(a: App) -> dict | None:
    """The bus's own periodic frames the scheduler runs now (None: no hub)."""
    hub = a.state.can.hub(BUS)
    return hub.sched.owned_jobs() if hub is not None else None


def _wait(a: App, check, seconds: float = 5.0) -> bool:
    """Run the event loop until check() holds (or the time is up)."""
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        run(a, asyncio.sleep(0.05))
    return check()


def test_can_restore_follows_what_runs() -> None:
    """A CAN bus restore never makes the bus send anything it doesn't send now (R1), judged
    by what the bus sends, not by its live settings' flags: listen-only stays (the version
    took part), a periodic frame under the same id with another identifier comes back off,
    one stopped by hand stays stopped, one that runs exactly so keeps running; loopback and
    the rest-bus simulation (stopped now) are kept so too. The simulated backend runs in
    this process."""
    # what the plan says, from settings alone
    ver = {"bus": {"listen_only": False, "loopback": False},
           "tx": {"enabled": True, "periodic": [
               {"id": "p1", "can_id": "123", "data": "01", "period_ms": 100, "enabled": True},
               {"id": "p2", "can_id": "18DAF110x", "data": "02", "period_ms": 50,
                "enabled": True}]},
           "signals": {"autostart": True, "databases": ["a.dbc"]}}
    live_d = {"bus": {"listen_only": False, "loopback": True},
              "tx": {"enabled": True, "periodic": [
                  {"id": "p1", "can_id": "123", "data": "01", "period_ms": 100,
                   "enabled": True},
                  {"id": "p2", "can_id": "18DAF110x", "data": "02", "period_ms": 50,
                   "enabled": True}]},
              "signals": {"autostart": True, "databases": []}}
    from ser2netweb.can.hub import periodic_spec
    from ser2netweb.can.config import PeriodicJob
    p1 = periodic_spec(PeriodicJob("p1", "123", "01", False, False, 100.0))
    sends_p1 = changes.Sending(runs=True, takes_part=True, own=True, jobs={"p1": p1})
    assert changes.transmit_plan(ver, live_d, sends_p1) == [
        "bus.loopback", "tx.periodic[p2] (0x18DAF110X)", "signals.autostart"], \
        changes.transmit_plan(ver, live_d, sends_p1)
    # the rest-bus simulation runs now: its start stays; the same signals: nothing restarts it
    assert "signals.autostart" not in changes.transmit_plan(
        ver, live_d, changes.Sending(runs=True, takes_part=True, own=True, jobs={"p1": p1},
                                     restbus=True))
    same_sig = {**live_d, "signals": ver["signals"]}
    assert "signals.autostart" not in changes.transmit_plan(ver, same_sig, sends_p1)
    # it sends nothing of its own now (it doesn't run): the live settings' frames, exactly so
    assert changes.transmit_plan(ver, {**live_d, "bus": {"loopback": False},
                                       "signals": ver["signals"]}, changes.Sending()) == []
    other = {**live_d, "bus": {"listen_only": True}, "signals": ver["signals"],
             "tx": {"enabled": True, "periodic": [
                 {"id": "p1", "can_id": "7DF", "data": "01", "period_ms": 100,
                  "enabled": True}]}}
    assert changes.transmit_plan(ver, other, changes.Sending()) == [
        "bus.listen_only", "tx.periodic[p1] (0x123)", "tx.periodic[p2] (0x18DAF110X)"], \
        changes.transmit_plan(ver, other, changes.Sending())
    from ser2netweb.can.config import CanBusConfig
    bus_cfg = CanBusConfig.from_dict({**ver, "id": BUS, "name": "x"})
    changes._transmit_off(bus_cfg, ["bus.listen_only", "bus.loopback",
                                    "tx.periodic[p2] (0x18DAF110X)", "signals.autostart"])
    assert bus_cfg.bus.listen_only is True and bus_cfg.bus.loopback is True and \
        [j.enabled for j in bus_cfg.tx.periodic] == [True, False] and \
        bus_cfg.signals.autostart is False, bus_cfg
    print("transmit plan: listen-only, loopback, a frame not sent exactly so, the rest-bus "
          "start (stopped now) stay off  OK")

    try:
        # L1: live switched to listen-only (it sends nothing); the version took part
        with App(config(can_buses=[_sim_bus("s2n-r1-l1")])) as a:
            run(a, a.state.can.start_all())
            assert _wait(a, lambda: _sent(a) and "p1" in _sent(a)), _sent(a)
            at(time.time() - 3600)
            run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            at(None)
            admin_t = Client(a, ADMIN_T)
            st, out, _h = admin_t.call("PATCH", f"/api/v1/can/buses/{BUS}",
                                       {"bus": {"listen_only": True}})
            assert st == 200, (st, out)
            assert _wait(a, lambda: _sent(a) == {}), _sent(a)
            import threading
            real_preview, where = changes.preview, []

            def preview(*args):   # (R4: the page's previews off the event loop)
                where.append(threading.current_thread() is threading.main_thread())
                return real_preview(*args)
            changes.preview = preview
            try:
                st, page, _h = Client(a, user="admin").call(
                    "GET", f"/changes?a={first}&b=live&can_bus={BUS}")
            finally:
                changes.preview = real_preview
            assert where == [False], f"the previews run in a worker thread {where}"
            assert "these come back off until someone starts them on its page: " \
                   "bus.listen_only." in page, page[-3000:]
            st, out, _h = admin_t.call("POST", "/api/v1/config/restore",
                                       {"version": first, "can_bus": BUS})
            assert st == 200 and out["transmit_off"] == ["bus.listen_only"], out
            assert a.state.config.get_can_bus(BUS).bus.listen_only is True
            run(a, asyncio.sleep(0.5))
            assert _sent(a) == {}, f"listen-only: it sends nothing after the restore {_sent(a)}"

        # L2: the version's p1 sent 0x7DF, the live p1 sends 0x123
        with App(config(can_buses=[_sim_bus("s2n-r1-l2", can_id="7DF")])) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            at(None)
            run(a, a.state.can.start_all())
            admin_t = Client(a, ADMIN_T)
            st, out, _h = admin_t.call("PATCH", f"/api/v1/can/buses/{BUS}", {"tx": {
                "periodic": [{"id": "p1", "can_id": "123", "data": "01", "period_ms": 100,
                              "enabled": True}]}})
            assert st == 200, (st, out)
            assert _wait(a, lambda: (_sent(a) or {}).get("p1", (0,))[0] == 0x123), _sent(a)
            st, out, _h = admin_t.call("POST", "/api/v1/config/restore",
                                       {"version": first, "can_bus": BUS})
            assert st == 200 and out["transmit_off"] == ["tx.periodic[p1] (0x7DF)"], out
            run(a, asyncio.sleep(0.5))
            assert _sent(a) == {}, f"0x7DF is never sent {_sent(a)}"
            job = a.state.config.get_can_bus(BUS).tx.periodic[0]
            assert job.can_id == "7DF" and job.enabled is False, job

        # the same frame running exactly so keeps running (nothing changes); stopped by
        # hand, it stays stopped
        with App(config(can_buses=[_sim_bus("s2n-r1-l3")])) as a:
            at(time.time() - 3600)
            run(a, a.state.write_config())
            first = a.state.store.backup_names()[0]
            at(None)
            run(a, a.state.can.start_all())
            assert _wait(a, lambda: _sent(a) and "p1" in _sent(a)), _sent(a)
            admin_t = Client(a, ADMIN_T)
            st, out, _h = admin_t.call("POST", "/api/v1/config/restore",
                                       {"version": first, "can_bus": BUS})
            assert st == 200 and out["transmit_off"] == [] and out["changed"] is False, out
            assert "p1" in (_sent(a) or {})
            a.state.can.hub(BUS).sched.remove_job("p1")   # (an admin's stop on the bus page)
            a.state.config.get_can_bus(BUS).notes = "edited"
            st, out, _h = admin_t.call("POST", "/api/v1/config/restore",
                                       {"version": first, "can_bus": BUS})
            assert st == 200 and out["transmit_off"] == ["tx.periodic[p1] (0x123)"], out
            run(a, asyncio.sleep(0.5))
            assert _sent(a) == {}, f"stopped by hand, it stays stopped {_sent(a)}"
        print("restore: a CAN bus sends nothing it doesn't send now (listen-only kept, a "
              "frame under the same id with another identifier off, one stopped by hand "
              "stays stopped, one running exactly so runs on)  OK")
    finally:
        at(None)


def test_lazy_summaries() -> None:
    """What changed into each version is worked out once, off the event loop, by one task
    per backups folder that concurrent listings share; a listing waits for it at most
    SUMMARY_WAIT_S and shows the rest as pending (M4)."""
    real_wait, real_summaries = changes.SUMMARY_WAIT_S, changes._summaries
    calls = []

    def counting(state, names):
        calls.append(len(names))
        time.sleep(0.3)
        return real_summaries(state, names)
    try:
        with App(config()) as a:
            t0 = time.time() - 3600
            for k in range(4):
                at(t0 + k * 60)
                a.state.config.session_timeout_s = 600 + k
                run(a, a.state.write_config())
            at(None)
            changes._summaries = counting
            changes.SUMMARY_WAIT_S = 0.05

            async def two() -> list:
                return await asyncio.gather(changes.versions(a.state, "admin"),
                                            changes.versions(a.state, "admin"))
            first, second = run(a, two())
            assert len(calls) == 1, f"one task for both listings: {calls}"
            assert all(v.pending for v in first[2:-1]) and first[-1].pending is False, \
                [(v.id, v.pending) for v in first]
            changes.SUMMARY_WAIT_S = 60.0   # (at most: the listing returns once they are done)
            vs = run(a, changes.versions(a.state, "admin"))
            assert not any(v.pending for v in vs) and all(
                v.changes is not None and v.changes.settings == ["general"] for v in vs[2:-1]), \
                [(v.id, v.pending, v.changes) for v in vs]
            n = len(calls)
            run(a, changes.versions(a.state, "admin"))
            assert len(calls) == n, "known summaries are not worked out again"
            import gc
            assert gc.isenabled(), "the collector runs again after the pass"
            print("summaries: one task for concurrent listings, pending until done, not "
                  "worked out again; the collector runs again after the pass  OK")
    finally:
        at(None)
        changes._summaries, changes.SUMMARY_WAIT_S = real_summaries, real_wait

    # the pass runs in a process of its own (no GIL or cyclic GC shared with the event loop)
    real_proc, real_cmd = changes._run_pass_process, changes.worker_command
    used = []

    def watching(state, folder, jobs, emit):
        ok = real_proc(state, folder, jobs, emit)
        used.append(ok)
        return ok
    try:
        with App(config()) as a:
            _versions(a, 4)
            changes._run_pass_process = watching
            vs = run(a, changes.versions(a.state, "admin"))
            assert used == [True] and not any(v.pending for v in vs) and all(
                v.changes is not None and v.changes.settings == ["general"]
                for v in vs[2:-1]), (used, [(v.id, v.pending, v.changes) for v in vs])
        # a process that can't start, or stops without an answer: worked out in a thread
        for command in (["/nonexistent/s2n-no-such-python"],
                        [sys.executable, "-c", "raise SystemExit(3)"]):
            used.clear()
            changes.worker_command = lambda c=command: list(c)
            with App(config()) as a:
                _versions(a, 3)
                vs = run(a, changes.versions(a.state, "admin"))
                assert used == [False] and all(
                    v.changes is not None and v.changes.settings == ["general"]
                    for v in vs[2:-1]), (command, used, [(v.id, v.changes) for v in vs])
        print("summaries: worked out in a process of their own; in a thread when it can't "
              "start or stops  OK")
    finally:
        changes._run_pass_process, changes.worker_command = real_proc, real_cmd

    # at shutdown the pass stops (its process ended), and none starts again
    real_delay = changes.PASS_DELAY_S
    try:
        with App(config()) as a:
            _versions(a, 8)
            # (1 s after each pair: the whole pass of 7 would take 7 s; the stop, much less
            # even on a busy machine)
            changes.PASS_DELAY_S = 1.0
            changes.SUMMARY_WAIT_S = 0.05
            vs = run(a, changes.versions(a.state, "admin"))
            assert any(v.pending for v in vs)
            started = time.monotonic()
            run(a, changes.stop_background(a.state))
            took = time.monotonic() - started
            n = len(changes._SUMMARIES.get(a.state.store.backup_dir, {}))
            assert took < 3.0 and n < 7, (took, n)
            assert not changes._PROCS, "the pass's process is gone"
            time.sleep(0.5)
            vs = run(a, changes.versions(a.state, "admin"))
            assert len(changes._SUMMARIES.get(a.state.store.backup_dir, {})) == n and any(
                v.pending for v in vs), "no pass after the stop"
            print("summaries: at shutdown the pass stops, none starts again  OK")
    finally:
        changes.PASS_DELAY_S, changes.SUMMARY_WAIT_S = real_delay, real_wait


def _versions(a: App, n: int) -> None:
    """n versions an hour ago, a minute apart, each with another session time-out."""
    t0 = time.time() - 3600
    for k in range(n):
        at(t0 + k * 60)
        a.state.config.session_timeout_s = 600 + k
        run(a, a.state.write_config())
    at(None)


def test_failed_reads_are_tried_again() -> None:
    """A backup whose read failed for now (in use, a permission) is tried again at the next
    pass, and is readable again once it reads; one whose content is no configuration stays
    unreadable (R6)."""
    folder = tempfile.mkdtemp(prefix="s2n-hist-read-")
    try:
        good = os.path.join(folder, "config-20261201T000000Z.json")
        with open(good, "w", encoding="utf-8") as fh:
            json.dump({"version": 1}, fh)
        bad = os.path.join(folder, "config-20261201T000100Z.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        binary = os.path.join(folder, "config-20261201T000200Z.json")
        with open(binary, "wb") as fh:
            fh.write(b"\xff\xfe\x00")
        os.mkdir(os.path.join(folder, "config-20261201T000300Z.json"))   # (no file: an OSError)
        assert changes._read_file(good)[1] == changes._OK
        assert changes._read_file(bad) == (None, changes._BAD)
        assert changes._read_file(binary) == (None, changes._BAD)
        assert changes._read_file(os.path.join(folder, "config-20261201T000300Z.json")) == (
            None, changes._AGAIN)

        # the pass says a file failed for now: unreadable meanwhile, its pairs not kept; read
        # at the next pass: readable, its pairs worked out
        real_proc = changes._run_pass_process
        failing = {"on": True}

        def flaky(state, folder, jobs, emit):
            def emit_flaky(msg):
                if failing["on"] and names[1] in msg["files"]:
                    msg = {**msg, "summary": None, "files": {
                        k: (changes._AGAIN if k == names[1] else v) for k, v in msg["files"].items()}}
                emit(msg)
            return real_proc(state, folder, jobs, emit_flaky)
        try:
            with App(config()) as a:
                _versions(a, 3)
                names = a.state.store.backup_names()
                changes._run_pass_process = flaky
                admin = Client(a, ADMIN_T)
                st, out, _h = admin.call("GET", "/api/v1/config/versions")
                rows = {v["id"]: v for v in out["versions"]}
                assert rows[names[1]]["readable"] is False and rows[names[0]]["pending"] is True, \
                    [(v["id"], v["readable"], v.get("pending")) for v in out["versions"]]
                failing["on"] = False
                st, out, _h = admin.call("GET", "/api/v1/config/versions")
                rows = {v["id"]: v for v in out["versions"]}
                assert all(rows[n]["readable"] for n in names) and all(
                    rows[n]["changes"] is not None and not rows[n].get("pending")
                    for n in names[:2]), \
                    [(v["id"], v["readable"], v.get("pending"), v["changes"])
                     for v in out["versions"]]
            if os.name == "posix" and os.geteuid() != 0:   # (a real failing read: permissions)
                changes._run_pass_process = real_proc
                with App(config()) as a:
                    _versions(a, 3)
                    names = a.state.store.backup_names()
                    path = os.path.join(a.state.store.backup_dir, names[1])
                    os.chmod(path, 0)
                    admin = Client(a, ADMIN_T)
                    st, out, _h = admin.call("GET", "/api/v1/config/versions")
                    rows = {v["id"]: v for v in out["versions"]}
                    assert rows[names[1]]["readable"] is False, rows[names[1]]
                    os.chmod(path, 0o600)
                    st, out, _h = admin.call("GET", "/api/v1/config/versions")
                    rows = {v["id"]: v for v in out["versions"]}
                    assert rows[names[1]]["readable"] is True and \
                        rows[names[1]]["changes"] is not None, rows[names[1]]
            print("summaries: a read that failed for now is tried again, readable once it "
                  "reads; content that is no configuration stays unreadable  OK")
        finally:
            changes._run_pass_process = real_proc

        # the pass's process as a frozen build starts it: the command line's first argument
        import subprocess
        sys.frozen = True   # type: ignore[attr-defined]
        try:
            assert changes.worker_command() == [sys.executable, changes.WORKER_ARG]
        finally:
            del sys.frozen   # type: ignore[attr-defined]
        here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        entry = [sys.executable, "-c", "import sys; from ser2netweb import cli; "
                 f"sys.exit(cli.main([{changes.WORKER_ARG!r}]))"]
        names = [os.path.basename(good), os.path.basename(bad)]
        done = subprocess.run(entry, input=json.dumps({"folder": folder, "jobs": [names]}),
                              capture_output=True, text=True, cwd=here, timeout=60)
        assert done.returncode == 0, done.stderr[-2000:]
        assert [json.loads(line) for line in done.stdout.splitlines()] == [
            {"older": names[0], "newer": names[1], "summary": None,
             "files": {names[0]: changes._OK, names[1]: changes._BAD}}], done.stdout
        done = subprocess.run(entry, input=json.dumps({"folder": folder,
                                                       "jobs": [["../x.json", names[1]]]}),
                              capture_output=True, text=True, cwd=here, timeout=60)
        assert done.returncode == 2 and not done.stdout, (done.returncode, done.stdout)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("summaries: the pass's process answers through the command line's entry, only "
          "for backup names  OK")


def test_section_labels() -> None:
    # every section of the settings has a name for the page (LDAP and OIDC are theirs)
    raw = [s for s in changes._sections(changes.full(AppConfig()))
           if section_label(s) == s and s not in ("LDAP", "OIDC")]
    assert raw == [], ("sections shown by their key", raw)
    assert section_label("history") == "Traffic history"
    print("every section of the settings has a name on the page  OK")


def main() -> None:
    test_section_labels()
    test_diff()
    test_match_audit()
    test_store_authors()
    test_versions_and_restore()
    test_pages()
    test_reload_keeps_a_version()
    test_capture_keeps_the_version_time()
    test_versions_without_ids()
    test_lazy_summaries()
    test_failed_reads_are_tried_again()
    test_list_agrees_with_diff()
    test_can_restore_sends_nothing()
    test_can_restore_follows_what_runs()
    print("\nPASS: change history: versions, differences, restore")


if __name__ == "__main__":
    main()
