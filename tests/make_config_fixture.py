"""Make tests/fixtures/config-<version>.json with the code of that release.

    python tests/make_config_fixture.py v2.8.0

Run by hand once per minor release, after its tag (CONTRIBUTING.md, Releases), from a git
checkout with the release tags; not in CI. It unpacks `git archive <tag> ser2netweb` (the
package was `app` up to 2.9.x) into a temporary folder and, with that release's code,
loads the previous fixture (an install upgraded from the release before), switches on
what the release added (FEATURES below: every new setting with a value other than its
default, dummy secrets; a part given only in part, such as the second CAN bus, gets the
rest from the release's defaults), checks that the release reads each of them as given
and without a note, adds an account made by that release's password hashing, validates
the result and saves it with the release's own ConfigStore, which writes config.json
exactly as that release does.

tests/test_upgrade_from_<X_Y>.py then loads the frozen file with the current code: a later
rename, a dropped key or a stricter rule that would reset or refuse a setting of that
release fails there. For a new minor release: add its entry to FEATURES (its new settings,
from its CHANGELOG section), run this with its tag and add a test for the new fixture like
tests/config/test_upgrade_from_2_8.py.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FIXTURES = os.path.join(HERE, "fixtures")


def _features_2_8_0(d: dict) -> None:
    """What 2.8.0 added to config.json, each set to a value other than its default."""
    d["admin_ui"]["language"] = "tr"
    d["notifications"] = {
        "enabled": True,
        "events": ["device_lost", "device_back", "start_failed", "client_connected",
                   "client_disconnected", "login_failed"],
        "repeat_s": 900,
        "webhook_url": "https://hooks.example.invalid/services/T0000/B0000/dummy-webhook-token",
        "webhook_format": "slack",
        "telegram_chat_id": "-1001234567890",
        "email_to": "ops@example.invalid, oncall@example.invalid",
        "email_from": "ser2net@example.invalid",
        "smtp_host": "smtp.example.invalid",
        "smtp_port": 465,
        "smtp_security": "ssl",
        "smtp_username": "ser2net-mailer",
        "smtp_password": "dummy-smtp-pass-2.8.0",
    }
    by_name = {m["name"]: m for m in d["mappings"]}
    # traffic traces: size and number of rotated files
    for name, mb, keep in (("PLC-1 raw", 2.5, 5), ("Telnet console", 50.0, 0),
                           ("Modbus gateway", 0.5, 1)):
        by_name[name]["options"].update(trace_max_mb=mb, trace_keep=keep)
    gw = by_name["Modbus gateway"]
    # Sparkplug B edge node, and the new point kinds: coils / discrete inputs (bool), a
    # writable coil and a writable holding register
    gw["mqtt"].update(payload_format="sparkplug_b", sparkplug_group_id="plant-2",
                      sparkplug_node_id="gw-line-2")
    gw["modbus_poll"]["points"][1]["writable"] = True     # count: fn 3, uint32
    gw["modbus_poll"]["points"] += [
        {"name": "pump_on", "unit": 1, "fn": 1, "address": 7, "dtype": "bool", "scale": 1.0,
         "writable": True},
        {"name": "door_open", "unit": 3, "fn": 2, "address": 0, "dtype": "bool",
         "scale": 1.0, "writable": False},
        {"name": "setpoint", "unit": 1, "fn": 3, "address": 40, "dtype": "int16",
         "scale": 0.5, "writable": True},
    ]


def _sha256(text: str) -> str:
    """A token's stored form (web.auth.hash_token: SHA-256 hex, the same in every release)."""
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _service(port: int, **kw) -> dict:
    """A CAN bus service (socketcand, slcan, cannelloni, pcap) as 3.2.0 writes one."""
    return {"enabled": True, "bind_ip": "127.0.0.1", "port": port, "allowed_client_ips": [],
            "tx": False, "max_clients": 8, "beacon": False, "udp": True, "tcp": False,
            "peer": "", **kw}


def _features_3_2_0(d: dict) -> None:
    """What 3.2.0 added: CAN buses (a SocketCAN one with every part set, a simulated one
    switched off), the accounts' own access tokens and the CAN notification events. No
    fixture was frozen for 2.9 to 3.1, so a few of their top-level settings (the instance
    name, the request log, the sign-in notice, retention, named API tokens) are set too."""
    d["admin_ui"].update(node_name="line-2-gw", request_log="changes",
                         login_notice="Authorised use only (fixture 3.2.0).",
                         login_notice_url="https://intranet.example.invalid/acceptable-use")
    d.update(external_users_expire_days=90, trace_max_age_days=30, log_max_age_days=180)
    d["notifications"]["mask_personal_data"] = True
    d["notifications"]["events"] += ["can_alert", "can_alert_cleared"]
    d["api_tokens"] = [
        {"id": "00000000000000e1", "name": "monitor", "sha256": _sha256("s2n_upgrade-3.2-monitor"),
         "role": "viewer", "created": 1764800000.0, "expires": 0.0}]
    d["personal_tokens"] = [
        {"id": "00000000000000f1", "name": "laptop", "sha256": _sha256("s2n_upgrade-3.2-op1"),
         "role": "operator", "created": 1764800100.0, "expires": 0.0, "user": "op1",
         "source": "local"},
        {"id": "00000000000000f2", "name": "ci-bench", "sha256": _sha256("s2n_upgrade-3.2-admin"),
         "role": "viewer", "created": 1764800200.0, "expires": 4102444800.0, "user": "admin",
         "source": "local"},
        {"id": "00000000000000f3", "name": "dir-script", "sha256": _sha256("s2n_upgrade-3.2-jdoe"),
         "role": "operator", "created": 1764800300.0, "expires": 0.0, "user": "jdoe",
         "source": "ldap"}]
    lab = {
        "id": "cccc00000001", "name": "lab-can", "enabled": True,
        "adapter": {"backend": "socketcan", "channel": "can0",
                    "match": {"serial": "014244-27449", "usb_path": "1-2:1.0"},
                    "pythoncan": {"interface": "kvaser", "channel": "0", "args": {}}},
        "bus": {"bitrate": 250000, "sample_point": 0.875, "sjw": 2, "fd": True,
                "data_bitrate": 2000000, "data_sample_point": 0.75, "data_sjw": 1,
                "listen_only": False, "one_shot": False, "restart_ms": 250,
                "berr_reporting": False, "tq": 0, "prop_seg": 0, "phase_seg1": 0,
                "phase_seg2": 0, "data_tq": 0, "data_prop_seg": 0, "data_phase_seg1": 0,
                "data_phase_seg2": 0, "fd_non_iso": False, "cc_len8_dlc": True,
                "loopback": False, "presume_ack": False, "triple_sampling": False,
                "tdc_mode": "auto", "tdcv": 0, "tdco": 0, "tdcf": 0, "manage": False},
        "tx": {"enabled": True, "allow_ids": "100-1FF, 7DF, 18DA0000x-18DAFFFFx",
               "rate_limit": 200, "max_age_ms": 1500, "window": 2, "stuck_ms": 500,
               "session_queue": 500, "max_load_percent": 60.0,
               "operators_may_configure": True,
               "periodic": [{"id": "hb", "can_id": "123", "data": "0102030405060708",
                             "fd": False, "brs": False, "period_ms": 100.0, "enabled": True,
                             "note": "heartbeat"},
                            {"id": "diag", "can_id": "18DAF110x", "data": "023E00",
                             "fd": True, "brs": True, "period_ms": 2000.0, "enabled": False,
                             "note": ""}]},
        "services": {
            "socketcand": _service(29536, beacon=True, tx=True,
                                   allowed_client_ips=["10.0.5.0/24"]),
            "slcan": _service(3333, max_clients=2),
            "cannelloni": _service(20000, peer="10.0.5.20:20000", tcp=True),
            "pcap": _service(29540)},
        "lend": {"enabled": True, "bind_ip": "0.0.0.0", "port": 3240,
                 "allowed_client_ips": ["10.0.5.0/24"], "max_minutes": 120,
                 "require_lease": True, "reattach_seconds": 120},
        "record": {"ring_frames": 200000, "trace": True, "format": "blf", "gzip": False,
                   "rotate_mb": 32.0, "rotate_minutes": 30.0, "keep_days": 14.0,
                   "keep_mb": 2048.0},
        "locks": {"max_minutes": 60},
        "signals": {"databases": ["powertrain.dbc"], "simulate": ["Gateway"],
                    "start_values": {"EngineData.EngineSpeed": 800},
                    "e2e": [{"message": "EngineData", "counter": "Counter",
                             "counter_step": 1, "counter_max": 15, "checksum": "Checksum",
                             "method": "crc8_autosar", "data_id": 4660}],
                    "history": 600, "sample_ms": 50, "autostart": True},
        "alerts": {"enabled": True, "max_per_minute": 5, "rules": [
            {"id": "busoff", "name": "Bus off", "kind": "bus_off", "enabled": True,
             "seconds": 10.0, "can_id": "", "periods": 3.0, "period_ms": 0.0, "message": "",
             "signal": "", "op": "above", "value": 0.0, "low": 0.0, "high": 0.0,
             "hysteresis": 0.0, "rate": 1.0, "delay_s": 0.0, "clear_s": 0.0,
             "repeat_s": 300.0},
            {"id": "hbmiss", "name": "", "kind": "id_missing", "enabled": True,
             "seconds": 10.0, "can_id": "123", "periods": 5.0, "period_ms": 100.0,
             "message": "", "signal": "", "op": "above", "value": 0.0, "low": 0.0,
             "high": 0.0, "hysteresis": 0.0, "rate": 1.0, "delay_s": 1.0, "clear_s": 2.0,
             "repeat_s": 60.0},
            {"id": "rpm", "name": "Engine speed", "kind": "signal", "enabled": False,
             "seconds": 10.0, "can_id": "", "periods": 3.0, "period_ms": 0.0,
             "message": "EngineData", "signal": "EngineSpeed", "op": "outside",
             "value": 0.0, "low": 600.0, "high": 6500.0, "hysteresis": 50.0, "rate": 1.0,
             "delay_s": 0.0, "clear_s": 0.0, "repeat_s": 60.0}]},
        "mqtt": {"enabled": True, "host": "broker.example.invalid", "port": 8883,
                 "base_topic": "lab/can0", "qos": 1, "tls": True, "username": "can-bridge",
                 "password": "dummy-can-mqtt-pass-3.2.0", "client_id": "lab-can-0",
                 "ca_file": "", "client_cert": "", "client_key": "",
                 "client_key_password": "", "tls_check_hostname": True, "protocol": "5",
                 "clean_start": False, "session_expiry_s": 3600, "message_expiry_s": 60,
                 "frames": "batch", "frame_ids": "100-1FF", "batch_ms": 200,
                 "signals": True, "value_format": "json", "retain": True,
                 "signals_ms": 250, "status": True, "status_s": 30,
                 "payload_format": "plain", "sparkplug_group_id": "ser2netweb",
                 "sparkplug_node_id": "", "sparkplug_primary_host_id": "",
                 "commands": True},
        "notes": "Bench 2, the gateway's powertrain CAN (fixture 3.2.0).",
    }
    bench = {"id": "cccc00000002", "name": "sim-bench", "enabled": False,
             "adapter": {"backend": "sim", "channel": "bench"},
             "bus": {"bitrate": 125000, "listen_only": False}, "notes": ""}
    d["can_buses"] = [lab, bench]


def _features_3_3_1(d: dict) -> None:
    """What 3.3 added (3.3.1 changed no setting): the updates section, set to install by
    itself in a window, from every kind of source, and its notification events."""
    d["updates"] = {
        "mode": "auto",
        "sources": [{"kind": "folder", "path": "/srv/ser2netweb-updates"},
                    {"kind": "url", "url": "https://updates.example.invalid/ser2netweb/"},
                    {"kind": "peer", "node": "gw-line-1"},
                    {"kind": "github"}],
        "check_every_h": 12,
        "window": {"days": ["sat", "sun"], "start": "03:30", "length_min": 90,
                   "missed": "at-start"},
        "require_github_match": False,
        "allow_peer_install": True,
    }
    d["notifications"]["events"] += ["update_available", "update_installed", "update_failed"]


def _features_3_4_0(d: dict) -> None:
    """What 3.4.0 added to config.json: the admin's switch for the accounts' access tokens,
    off (its live and default settings changed nothing in the file's format)."""
    d["personal_tokens_enabled"] = False


def _features_3_5_0(d: dict) -> None:
    """What 3.5.0 added to config.json: the update ring (early, with a wait), two tokens
    with a scope (Fleet: monitor, Fleet: monitor and update; kept without a role, the scope
    decides) and a remote node of the Fleet updates page (HTTPS with a confirmed
    certificate, monitor only)."""
    d["updates"]["ring"] = "early"
    d["updates"]["ring_wait_days"] = 3
    d["scoped_api_tokens"] = [
        {"id": "00000000000000f1", "name": "fleet-watch",  # s2n_fleet-monitor-made-by-3.5.0-…
         "sha256": "985b29e6e57314c8078bb0d53b598c8a2d1c88407ccb4802364e7c67cbed20d3",
         "scope": "fleet-monitor", "created": 1765400000.0, "expires": 0.0},
        {"id": "00000000000000f2", "name": "fleet-hq",  # s2n_fleet-update-made-by-3.5.0-…
         "sha256": "8b73ce45f1153a5897460d0d57cafee90f070b12c9a337d65e71fcb4efdeb1d4",
         "scope": "fleet-update", "created": 1765400100.0, "expires": 1893456000.0}]
    d["fleet"] = {"nodes": [
        {"id": "00000000000000a1", "name": "hall-b-gateway",
         "url": "https://hall-b.example.invalid:8443",
         "token": "s2n_dummy-remote-node-token-3.5.0",
         "tls_sha256": "ab" * 32, "plain_http_trusted": False, "may_install": False}]}


def _features_3_7_2(d: dict) -> None:
    """What 3.6.0 to 3.7.2 added to config.json, as the release's own REST calls store it:
    the bootloader environment (#201, #221) — a U-Boot profile whose board settings (a
    two-step webhook reset with its URLs and a header line, a keyed autoboot stop, a
    prompt, pacing, a Linux login) are 3.7's profile fields, a custom one (another
    bootloader's templates), two mappings' default environments on them and the reset
    queue —, the traffic history's default size and Syslog forwarding. tests/config/
    test_upgrade_from_3_7.py adds the data folder (one more mapping's snapshots: a pull
    with the built-in settings)."""
    from ser2netweb.bootenv import section
    from ser2netweb.bootenv.profile import parse_profile
    pdu = "https://pdu.example.invalid/outlets/{outlet}"
    lab, _w = parse_profile({
        "type": "uboot", "description": "lab boards (made by 3.7.2)",
        "vars": {"bootdelay": "3", "ipaddr": "{ip}", "serverip": "10.0.0.1"},
        "params": [{"name": "ip", "kind": "ipv4"}, {"name": "outlet", "default": "1"}],
        "options": {"prompt": "=> ", "char_delay_ms": 2, "line_delay_ms": 20,
                    "timeout_s": 15, "reboot_verify": True, "method": "auto",
                    "autoboot": {"key": "text", "timeout_s": 20},
                    "reset": {"method": "webhook", "webhook_mode": "two_step", "off_s": 3,
                              "off_body": '{"outlet": "{outlet}", "state": "off"}',
                              "on_body": '{"outlet": "{outlet}", "state": "on"}'},
                    "linux": {"user": "admin", "sudo": True}},
        "credentials": {"stop_string": "dummy-stop-3.7.2",
                        "login_password": "dummy-login-3.7.2",
                        "webhook_off_url": pdu + "/off", "webhook_on_url": pdu + "/on",
                        "webhook_header": "Authorization: Bearer dummy-pdu-token-3.7.2"}})
    dev, _w = parse_profile({
        "type": "custom", "description": "a device CLI",
        "vars": {"mode": "auto"},
        "custom": {"set": "config set {name} {value}", "delete": "config unset {name}",
                   "save": "config save", "read": "config show", "quote": "double",
                   "errors": ["ERR"]},
        "options": {"prompt": "dev> ", "timeout_s": 20}})
    bootenv = {"profiles": {"lab-uboot": lab, "dev-cli": dev}, "mappings": {}}
    by_name = {m["name"]: m["id"] for m in d["mappings"]}
    bootenv["mappings"][by_name["PLC-1 raw"]] = section.parse_default(
        {"profile": "lab-uboot", "values": {"ip": "10.0.0.31", "outlet": "4"},
         "expect": {"serial#": "LAB-0001"}}, bootenv)
    bootenv["mappings"][by_name["Serial bridge"]] = section.parse_default(
        {"profile": "dev-cli", "mode": "exact"}, bootenv)
    bootenv["reset_queue"] = section.parse_reset_queue({"in_flight": 2, "gap_s": 0.5,
                                                        "wait_max_s": 120})
    d["bootenv"] = bootenv
    d["history"] = {"default_mb": 250}
    d["syslog"] = {"enabled": True, "host": "logs.example.invalid", "port": 1514,
                   "transport": "tcp", "facility": "local3"}


# version -> (the fixture it builds on, what the release added, an account made by it)
FEATURES = {
    "2.8.0": ("2.7.1", _features_2_8_0, ("op28", "operator", "new-in-2.8.0-pass-1")),
    "3.2.0": ("2.8.0", _features_3_2_0, ("can32", "operator", "new-in-3.2.0-pass-1")),
    "3.3.1": ("3.2.0", _features_3_3_1, ("upd33", "admin", "new-in-3.3.1-pass-1")),
    "3.4.0": ("3.3.1", _features_3_4_0, ("live34", "operator", "new-in-3.4.0-pass-1")),
    "3.5.0": ("3.4.0", _features_3_5_0, ("ring35", "admin", "new-in-3.5.0-pass-1")),
    "3.7.2": ("3.5.0", _features_3_7_2, ("boot37", "admin", "new-in-3.7.2-pass-1")),
}


def package_of(tag: str) -> str:
    """The name of the release's package: ser2netweb, or app up to 2.9.x."""
    found = subprocess.run(["git", "cat-file", "-e", f"{tag}:ser2netweb"], cwd=ROOT,
                           capture_output=True)
    return "ser2netweb" if found.returncode == 0 else "app"


def _changed(given, saved, path: str = "") -> list[str]:
    """The paths of the values in `given` that `saved` lacks or has otherwise."""
    if isinstance(given, dict):
        if not isinstance(saved, dict):
            return [path or "/"]
        return [p for k, v in given.items()
                for p in ([f"{path}{k}"] if k not in saved else
                          _changed(v, saved[k], f"{path}{k}."))]
    if isinstance(given, list):
        if not isinstance(saved, list) or len(saved) != len(given):
            return [path.rstrip(".") or "/"]
        return [p for i, (a, b) in enumerate(zip(given, saved))
                for p in _changed(a, b, f"{path}[{i}].")]
    return [] if given == saved and type(given) is type(saved) else [path.rstrip(".")]


def _inside(root: str, version: str, previous_path: str, out_path: str) -> None:
    """Runs in a child process with the release's code first on sys.path."""
    import importlib

    sys.path.insert(0, root)
    name = "ser2netweb" if os.path.isdir(os.path.join(root, "ser2netweb")) else "app"
    package = importlib.import_module(name)
    config = importlib.import_module(f"{name}.config")
    AppConfig, ConfigStore, User = config.AppConfig, config.ConfigStore, config.User
    hash_password = importlib.import_module(f"{name}.web.auth").hash_password

    assert package.__version__ == version, (package.__version__, version)
    _prev, features, (user, role, password) = FEATURES[version]
    with open(previous_path, encoding="utf-8") as fh:
        cfg = AppConfig.from_dict(json.load(fh))  # the upgrade, as that release loads it
    d = json.loads(json.dumps(cfg.to_dict()))
    features(d)
    cfg = AppConfig.from_dict(d)
    assert not cfg.load_notes, f"the release noted a feature setting: {cfg.load_notes}"
    again = json.loads(json.dumps(cfg.to_dict()))
    lost = _changed(d, again)  # (a part given only in part gets the rest as defaults)
    assert not lost, f"the release dropped or changed a feature setting on load: {lost}"
    cfg.users.append(User.from_dict({"username": user, "password_hash": hash_password(password),
                                     "role": role, "pwd_version": 1}))
    ConfigStore(out_path).save(cfg)  # validates, then writes as the release does


def main(argv) -> int:
    if argv[:1] == ["--inside"]:
        _inside(*argv[1:5])
        return 0
    for tag in argv:
        version = tag.lstrip("v")
        if version not in FEATURES:
            sys.stderr.write(f"{tag}: add the release's settings to FEATURES first\n")
            return 1
        previous = os.path.join(FIXTURES, f"config-{FEATURES[version][0]}.json")
        tmp = tempfile.mkdtemp(prefix="s2n_fixture_")
        try:
            archive = subprocess.run(["git", "archive", tag, package_of(tag)], cwd=ROOT,
                                     check=True, capture_output=True).stdout
            subprocess.run(["tar", "-x", "-C", tmp], input=archive, check=True)
            out = os.path.join(tmp, "data", "config.json")
            res = subprocess.run([sys.executable, os.path.abspath(__file__), "--inside", tmp,
                                  version, previous, out], cwd=tmp, capture_output=True,
                                 text=True, encoding="utf-8")
            if res.returncode:
                sys.stderr.write(res.stderr)
                return 1
            name = os.path.join(FIXTURES, f"config-{version}.json")
            shutil.copyfile(out, name)
            print(f"wrote {os.path.relpath(name, ROOT)}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
