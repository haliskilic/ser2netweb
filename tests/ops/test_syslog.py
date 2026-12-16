"""Centralized RFC 5424 Syslog streaming (ser2netweb/syslog_out.py):
formatting, framing, config validation, UDP/TCP/TLS delivery, personal data
masking, reconnect/drop behavior, Settings UI form + test button, live reload,
and /metrics series.

Run: python3 tests/ops/test_syslog.py
"""
from __future__ import annotations

import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._asgi import App, _close_loggers, cookies as parse_cookies
from ser2netweb import reload as cfg_reload
from ser2netweb import syslog_out
from ser2netweb.config import (
    AppConfig, ConfigError, ConfigStore, SyslogSettings,
)
from ser2netweb.state import AppState
from ser2netweb.web import auth, selfsigned
from ser2netweb.web.routes.system import METRIC_INFO, metrics_text


RFC5424_RE = re.compile(
    r"^<(\d{1,3})>1 "
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z) "
    r"(\S+) (\S+) (\S+) (\S+) "
    r"(\[(?:\\.|[^\]\\])*\]|-)"
    r"(?: (.*))?$"
)


def _wait_for(pred, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


def test_format_and_framing():
    raw = syslog_out.format_rfc5424(
        facility="local0",
        severity=syslog_out.SEVERITY_WARNING,
        timestamp=1700000000.123456,
        hostname="gw 01\tbad",
        app_name="ser2net web",
        procid="42",
        msgid="audit",
        sd_params={
            "stream": "audit",
            "detail": 'a="1" \\ ] \nline2',
            "empty": "",
        },
        message="hello\r\nworld — türkçe",
    )
    text = raw.decode("utf-8")
    m = RFC5424_RE.match(text)
    assert m, f"not RFC 5424: {text!r}"
    # local0 (16) * 8 + WARNING (4) = 132
    assert m.group(1) == "132"
    assert m.group(2) == "2023-11-14T22:13:20.123456Z"
    assert m.group(3) == "gw01bad"
    assert m.group(4) == "ser2netweb"
    assert m.group(5) == "42"
    assert m.group(6) == "audit"
    assert m.group(7) == r'[ser2netweb@32473 stream="audit" detail="a=\"1\" \\ \]  line2"]'
    assert m.group(8) == "hello  world — türkçe"

    # Empty SD renders as '-'
    no_sd = syslog_out.format_rfc5424(sd_params=None, message="plain").decode("utf-8")
    assert " - plain" in no_sd

    # Octet-counting framing
    oct_framed = syslog_out.frame_message(raw, "tcp", "octet-counting")
    assert oct_framed == f"{len(raw)} ".encode("ascii") + raw

    # Newline framing
    nl_framed = syslog_out.frame_message(raw, "tcp", "newline")
    assert nl_framed.endswith(b"\n") and b"\n" not in nl_framed[:-1]

    # UDP UTF-8 safe truncation
    big = ("ş" * 40000).encode("utf-8")  # 80,000 bytes (2 bytes per char)
    udp_cut = syslog_out.frame_message(big, "udp", "octet-counting")
    assert len(udp_cut) <= syslog_out.UDP_MAX_BYTES
    udp_cut.decode("utf-8")  # must not cut mid-codepoint
    print("RFC 5424 formatting & framing (octet-counting, newline, UDP UTF-8 cut)  OK")


def test_config_validation_and_defaults():
    cfg = AppConfig()
    assert cfg.syslog == SyslogSettings()
    assert not cfg.syslog.enabled
    assert cfg.syslog.tls_verify is True
    assert cfg.syslog.mask_personal_data is False
    # Default syslog is omitted from config.json (backwards compatible)
    assert "syslog" not in cfg.to_dict()

    # Hand-edited protective fields stay safe (even string "false" keeps protective True)
    loaded = AppConfig.from_dict({"syslog": {"tls_verify": "false", "mask_personal_data": "false"}})
    assert loaded.syslog.tls_verify is True
    assert loaded.syslog.mask_personal_data is True

    # Invalid enabled configs are rejected
    bad_cases = [
        {"enabled": True, "host": ""},
        {"enabled": True, "host": "bad host"},
        {"enabled": True, "host": "127.0.0.1", "port": 0},
        {"enabled": True, "host": "127.0.0.1", "port": 70000},
        {"enabled": True, "host": "127.0.0.1", "transport": "sctp"},
        {"enabled": True, "host": "127.0.0.1", "framing": "null"},
        {"enabled": True, "host": "127.0.0.1", "facility": "bogus"},
        {"enabled": True, "host": "127.0.0.1", "streams": []},
        {"enabled": True, "host": "127.0.0.1", "app_name": "has space"},
    ]
    for case in bad_cases:
        s = SyslogSettings.from_dict(case)
        try:
            s.validate()
        except ConfigError:
            pass
        else:
            raise AssertionError(f"expected ConfigError for {case!r}")

    # Valid enabled config is serialized
    cfg.syslog = SyslogSettings(enabled=True, host="127.0.0.1", port=1514, transport="tcp")
    cfg.validate()
    dumped = cfg.to_dict()
    assert dumped["syslog"]["host"] == "127.0.0.1"
    roundtrip = AppConfig.from_dict(dumped)
    assert roundtrip.syslog == cfg.syslog
    print("SyslogSettings defaults, omission, protective fields & validation  OK")


def test_udp_delivery_and_streams():
    received: list[bytes] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.settimeout(0.2)
    stop_flag = threading.Event()

    def reader():
        while not stop_flag.is_set():
            try:
                data, _ = srv.recvfrom(65535)
                received.append(data)
            except socket.timeout:
                continue
            except OSError:
                break

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        with tempfile.TemporaryDirectory(prefix="s2n_syslog_udp_") as d:
            cfg = AppConfig()
            cfg.admin_ui.node_name = "lab-gw-1"
            cfg.syslog = SyslogSettings(
                enabled=True,
                host="127.0.0.1",
                port=port,
                transport="udp",
                facility="local3",
                streams=["audit", "alerts", "system"],
            )
            store = ConfigStore(os.path.join(d, "config.json"))
            store.save(cfg)
            st = AppState(store, cfg)
            st.syslog.start()
            try:
                # Audit stream
                st.audit("10.0.5.42", "login", "ok", user="alice")
                # Alert stream (even while webhook/email notifications are disabled!)
                assert not st.config.notifications.enabled
                st.notifier.emit("device_lost", "m1", "tty0", "unplugged")
                # System stream
                st.log("WARNING: test system message")

                assert _wait_for(lambda: len(received) >= 3), f"got {len(received)}: {received}"
                # Ensure no duplication (audit does not also go through system)
                time.sleep(0.1)
                assert len(received) == 3, f"expected 3 records, got {len(received)}"

                texts = [r.decode("utf-8") for r in received]
                for t in texts:
                    assert RFC5424_RE.match(t), f"bad RFC 5424: {t!r}"
                    assert " lab-gw-1 ser2netweb " in t
                assert any('stream="audit"' in t and 'user="alice"' in t and 'ip="10.0.5.42"' in t
                           for t in texts), texts
                assert any('stream="alerts"' in t and 'event="device_lost"' in t
                           and 'mapping="tty0"' in t for t in texts), texts
                assert any('stream="system"' in t and "<156>1 " in t
                           and "WARNING: test system message" in t for t in texts), texts

                # One-shot test_send over UDP
                assert syslog_out.test_send(cfg.syslog, "lab-gw-1", cfg.instance_id) == ""
                assert _wait_for(lambda: len(received) >= 4)
                assert 'stream="test"' in received[-1].decode("utf-8")

                status = st.syslog.status()
                assert status["up"] is True
                assert status["sent_total"] == 3
                assert status["failed_total"] == 0
                assert status["dropped_total"] == 0
            finally:
                st.syslog.stop(timeout=2.0)
                _close_loggers()
    finally:
        stop_flag.set()
        srv.close()
        th.join(timeout=1.0)
    print("UDP delivery across audit, alerts (notifications off), system & test_send  OK")


def _start_tcp_collector(ssl_ctx: ssl.SSLContext | None = None):
    received: list[bytes] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]
    stop_flag = threading.Event()
    conns: list[socket.socket] = []

    def accept_loop():
        while not stop_flag.is_set():
            try:
                raw_conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn: socket.socket = raw_conn
            if ssl_ctx is not None:
                try:
                    conn = ssl_ctx.wrap_socket(raw_conn, server_side=True)
                except OSError:
                    raw_conn.close()
                    continue
            conn.settimeout(0.2)
            conns.append(conn)
            threading.Thread(target=read_conn, args=(conn,), daemon=True).start()

    def read_conn(conn: socket.socket):
        try:
            while not stop_flag.is_set():
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                received.append(bytes(chunk))
        finally:
            conn.close()

    th = threading.Thread(target=accept_loop, daemon=True)
    th.start()

    def close_all():
        stop_flag.set()
        for c in list(conns):
            try:
                c.close()
            except OSError:
                pass
        srv.close()
        th.join(timeout=1.0)

    return port, received, close_all


def test_tcp_framing_and_tls():
    # 1. TCP octet-counting + newline
    for framing in ("octet-counting", "newline"):
        port, chunks, close_srv = _start_tcp_collector()
        try:
            s = SyslogSettings(
                enabled=True, host="127.0.0.1", port=port,
                transport="tcp", framing=framing, streams=["audit"],
            )
            fwd = syslog_out.SyslogForwarder(lambda s=s: s, hostname_fn=lambda: "tcp-host")
            fwd.start()
            try:
                assert fwd.emit_audit("192.168.1.9", "mapping_save", "m1", user="bob")
                assert _wait_for(lambda: b"mapping_save" in b"".join(chunks))
                raw = b"".join(chunks)
                if framing == "octet-counting":
                    length_s, rest = raw.split(b" ", 1)
                    assert int(length_s) == len(rest)
                    assert RFC5424_RE.match(rest.decode("utf-8"))
                else:
                    assert raw.endswith(b"\n")
                    assert RFC5424_RE.match(raw[:-1].decode("utf-8"))
                assert syslog_out.test_send(s, "tcp-host", "inst1") == ""
            finally:
                fwd.stop(timeout=2.0)
        finally:
            close_srv()

    # 2. TLS 1.2+ with custom CA (self-signed cert) + untrusted rejection
    with tempfile.TemporaryDirectory(prefix="s2n_syslog_tls_") as d:
        cert_path = os.path.join(d, "collector.crt")
        key_path = os.path.join(d, "collector.key")
        selfsigned.generate(cert_path, key_path, common_name="127.0.0.1")
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        server_ctx.load_cert_chain(cert_path, key_path)
        port, chunks, close_srv = _start_tcp_collector(ssl_ctx=server_ctx)
        try:
            # Without CA file & tls_verify=True -> must reject self-signed cert
            bad_tls = SyslogSettings(
                enabled=True, host="127.0.0.1", port=port,
                transport="tls", tls_verify=True, ca_file="",
            )
            err = syslog_out.test_send(bad_tls, "tls-host", "inst1")
            assert err != "", "expected certificate verification failure"

            # With custom CA file -> succeeds over TLS 1.2+
            good_tls = SyslogSettings(
                enabled=True, host="127.0.0.1", port=port,
                transport="tls", framing="octet-counting",
                tls_verify=True, ca_file=cert_path, streams=["alerts"],
            )
            assert syslog_out.test_send(good_tls, "tls-host", "inst1") == ""
            fwd = syslog_out.SyslogForwarder(lambda: good_tls, hostname_fn=lambda: "tls-host")
            fwd.start()
            try:
                assert fwd.emit_alert("can_alert", mapping="can0", detail="bus-off")
                assert _wait_for(lambda: b"can_alert" in b"".join(chunks))
                assert fwd.status()["connected"] is True
                assert fwd.status()["sent_total"] == 1
            finally:
                fwd.stop(timeout=2.0)

            # With tls_verify=False -> succeeds without CA file
            unverified = SyslogSettings(
                enabled=True, host="127.0.0.1", port=port,
                transport="tls", tls_verify=False, ca_file="",
            )
            assert syslog_out.test_send(unverified, "tls-host", "inst1") == ""
        finally:
            close_srv()
    print("TCP (octet-counting + newline) and TLS 1.2+ (CA verify + reject + no-verify)  OK")


def test_mask_personal_data():
    port, chunks, close_srv = _start_tcp_collector()
    try:
        s = SyslogSettings(
            enabled=True, host="127.0.0.1", port=port,
            transport="tcp", framing="newline",
            streams=["audit", "alerts", "system"],
            mask_personal_data=True,
        )
        fwd = syslog_out.SyslogForwarder(lambda: s, hostname_fn=lambda: "priv-gw")
        fwd.start()
        try:
            fwd.emit_audit("10.0.5.77", "login_failed", "user 'secretuser' from 10.0.5.77",
                           user="secretuser")
            fwd.emit_audit("10.0.5.77", "user_delete", "alice (operator)", user="admin")
            fwd.emit_alert("client_connected", mapping="m1", detail="10.0.5.99:54321")
            fwd.emit_alert("client_disconnected", mapping="m1",
                           detail="[2001:db8:5:1234::9]:9000")
            fwd.emit_alert("login_failed", mapping="",
                           detail='user "O\'Brien" from 192.168.9.44: wrong password')
            fwd.emit_alert("peer_offline", mapping="node-b",
                           detail="peer:10.0.5.88 ::ffff:192.0.2.128 2001:db8:1:2:3:4:5:6:12345")
            fwd.emit_alert("content_match", mapping="m1",
                           detail="rule 'pw' matched: PASSWORD=topsecret",
                           extra={"rule": "pw", "direction": "from_device",
                                  "excerpt": "PASSWORD=topsecret"})
            fwd.emit_system("client 10.20.30.40 connected")
            fwd.emit_system("[m1] content rule 'pw' matched from device: RAW_SECRET_EXCERPT")
            fwd.emit_system("login: carol (admin, local) from 10.20.30.41")
            assert _wait_for(lambda: b"".join(chunks).count(b"\n") >= 10)
            blob = b"".join(chunks).decode("utf-8")
            for forbidden in ("secretuser", "alice", "O'Brien", "carol",
                              "10.0.5.77", "10.0.5.88", "10.0.5.99", "192.0.2.128",
                              "2001:db8:5:1234::9", "2001:db8:1:2:3:4:5:6",
                              "192.168.9.44", "topsecret", "RAW_SECRET_EXCERPT",
                              "10.20.30.40", "10.20.30.41"):
                assert forbidden not in blob, f"personal data leaked ({forbidden!r}) in:\n{blob}"
            assert "10.0.5.x" in blob
            assert "192.0.2.x" in blob
            assert "2001:db8:5::/48" in blob
            assert "2001:db8:1::/48" in blob
            assert "192.168.9.x" in blob
            assert "10.20.30.x" in blob
        finally:
            fwd.stop(timeout=2.0)
    finally:
        close_srv()
    print("Personal data masking (IPv4/IPv6/mapped, quotes, audit/system/excerpts)  OK")


def test_queue_bounds_and_unreachable_nonblocking():
    # Find a closed TCP port
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    closed_port = probe.getsockname()[1]
    probe.close()

    errors: list[str] = []
    s = SyslogSettings(
        enabled=True, host="127.0.0.1", port=closed_port,
        transport="tcp", streams=["system"],
    )
    fwd = syslog_out.SyslogForwarder(lambda: s, on_error=errors.append, max_queue=4)
    fwd.start()
    try:
        # Enqueue 10 messages rapidly; never blocks and drops excess cleanly
        t0 = time.monotonic()
        for i in range(10):
            fwd.emit_system(f"msg {i}")
        elapsed = time.monotonic() - t0
        assert elapsed < 0.2, f"emit_system blocked for {elapsed:.2f}s"

        assert _wait_for(lambda: fwd.status()["failed_total"] >= 1, timeout=8.0)
        st = fwd.status()
        assert st["up"] is False
        assert st["last_error"] != ""
        assert st["dropped_total"] >= 5
        assert len(errors) == 1  # rate-limited to once per ERROR_LOG_S
    finally:
        fwd.stop(timeout=0.0)  # zero timeout exits immediately without blocking
    print("Non-blocking bounded queue, drop counter & immediate stop(0)  OK")


def test_settings_ui_reload_and_metrics():
    port, chunks, close_srv = _start_tcp_collector()
    try:
        cfg_dict = {
            "users": [{
                "username": "admin",
                "password_hash": auth.hash_password("Password123!"),
                "role": "admin",
            }],
        }
        with App(cfg_dict) as a:
            state = a.state
            state.syslog.start()
            try:
                # Sign in via ASGI helper
                st, hdrs, _ = a.call("GET", "/login")
                assert st == 200
                cookies = parse_cookies(hdrs)
                csrf_name = next(k for k in cookies if auth.CSRF_COOKIE in k)
                csrf = cookies[csrf_name][0]
                st, hdrs, _ = a.call("POST", "/login", fields={
                    "username": "admin", "password": "Password123!", "_csrf": csrf,
                }, headers={"Cookie": f"{csrf_name}={csrf}"})
                assert st == 303
                sess_cookies = parse_cookies(hdrs)
                sess_name = next(k for k in sess_cookies if auth.SESSION_COOKIE in k)
                cookie_hdr = f"{csrf_name}={csrf}; {sess_name}={sess_cookies[sess_name][0]}"

                # Metrics while disabled -> no ser2net_syslog_* series
                m_off = a.loop.run_until_complete(metrics_text(state))
                assert "ser2net_syslog_" not in m_off

                # Invalid POST (empty host while enabled) -> 400 with section refilled
                st, _hdrs, _body = a.call("POST", "/settings/syslog", fields={
                    "_csrf": csrf, "syslog_enabled": "1", "syslog_host": "",
                    "syslog_port": "514", "syslog_transport": "tcp",
                    "syslog_framing": "octet-counting", "syslog_facility": "local0",
                    "syslog_stream_audit": "1", "syslog_app_name": "ser2netweb",
                }, headers={"Cookie": cookie_hdr})
                assert st == 400

                # Invalid POST (missing CA file with TLS verify enabled) -> 400 with message
                st, _hdrs, body_ca = a.call("POST", "/settings/syslog", fields={
                    "_csrf": csrf, "syslog_enabled": "1", "syslog_host": "127.0.0.1",
                    "syslog_port": "6514", "syslog_transport": "tls",
                    "syslog_framing": "octet-counting", "syslog_facility": "local0",
                    "syslog_stream_audit": "1", "syslog_app_name": "ser2netweb",
                    "syslog_tls_verify": "1", "syslog_ca_file": "/nonexistent/ca.pem",
                }, headers={"Cookie": cookie_hdr})
                assert st == 400 and "ca.pem" in body_ca

                # Invalid POST (non-numeric port) -> 400 and refills typed host
                st, _hdrs, body_port = a.call("POST", "/settings/syslog", fields={
                    "_csrf": csrf, "syslog_enabled": "1", "syslog_host": "siem.refill.local",
                    "syslog_port": "notaport", "syslog_transport": "tcp",
                    "syslog_framing": "octet-counting", "syslog_facility": "local0",
                    "syslog_stream_audit": "1", "syslog_app_name": "ser2netweb",
                }, headers={"Cookie": cookie_hdr})
                assert st == 400 and "siem.refill.local" in body_port

                # Invalid POST (disabled with out-of-range port + test) -> 400
                st, _hdrs, _body = a.call("POST", "/settings/syslog", fields={
                    "_csrf": csrf, "syslog_host": "127.0.0.1", "syslog_port": "99999",
                    "syslog_transport": "tcp", "syslog_framing": "octet-counting",
                    "syslog_facility": "local0", "syslog_stream_audit": "1",
                    "syslog_app_name": "ser2netweb", "then": "test",
                }, headers={"Cookie": cookie_hdr})
                assert st == 400

                # Valid POST + Test button -> 303 redirect to #syslog & test record received
                old_env = os.environ.get("SER2NETWEB_NODE_NAME")
                os.environ["SER2NETWEB_NODE_NAME"] = "env-node-name"
                try:
                    st, hdrs, _body = a.call("POST", "/settings/syslog", fields={
                        "_csrf": csrf, "syslog_enabled": "1", "syslog_host": "127.0.0.1",
                        "syslog_port": str(port), "syslog_transport": "tcp",
                        "syslog_framing": "newline", "syslog_facility": "local0",
                        "syslog_stream_audit": "1", "syslog_stream_alerts": "1",
                        "syslog_app_name": "ser2netweb", "syslog_tls_verify": "1",
                        "then": "test",
                    }, headers={"Cookie": cookie_hdr})
                finally:
                    if old_env is None:
                        os.environ.pop("SER2NETWEB_NODE_NAME", None)
                    else:
                        os.environ["SER2NETWEB_NODE_NAME"] = old_env
                loc = dict(hdrs).get("location", "")
                assert st == 303 and loc.endswith("/settings#syslog"), (st, loc)
                assert _wait_for(lambda: b"ser2netweb syslog test message" in b"".join(chunks))
                assert b" env-node-name ser2netweb " in b"".join(chunks)

                # Metrics while enabled -> all 4 series present and in METRIC_INFO
                m_on = a.loop.run_until_complete(metrics_text(state))
                for metric in (
                    "ser2net_syslog_up",
                    "ser2net_syslog_sent_total",
                    "ser2net_syslog_failed_total",
                    "ser2net_syslog_dropped_total",
                ):
                    assert metric in METRIC_INFO
                    assert f"{metric}{{" in m_on, f"missing {metric} in /metrics"

                # Settings page renders status cleanly
                st, _hdrs, page_body = a.call("GET", "/settings",
                                              headers={"Cookie": cookie_hdr})
                assert st == 200 and 'id="syslog"' in page_body

                # Live reload disabling syslog stops forwarding cleanly
                before = cfg_reload.capture(state.config)
                state.config.syslog = SyslogSettings(enabled=False)
                applied = a.loop.run_until_complete(cfg_reload.apply_changes(state, before))
                assert "syslog" in applied.sections
                assert state.syslog.status()["enabled"] is False
            finally:
                state.syslog.stop(timeout=2.0)
    finally:
        close_srv()
    print("Settings UI POST/test, /metrics series & live reload  OK")


def main():
    test_format_and_framing()
    test_config_validation_and_defaults()
    test_udp_delivery_and_streams()
    test_tcp_framing_and_tls()
    test_mask_personal_data()
    test_queue_bounds_and_unreachable_nonblocking()
    test_settings_ui_reload_and_metrics()
    print("\nPASS: centralized RFC 5424 Syslog streaming")


if __name__ == "__main__":
    main()
