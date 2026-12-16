"""Centralized RFC 5424 Syslog streaming (UDP / TCP / TLS).

Forwards audit records, operational & content-watch alerts, and (optionally)
service log lines to an external Syslog / SIEM collector (rsyslog, syslog-ng,
Graylog, Splunk, Vector/Loki) using RFC 5424 structured messages:

  <PRI>1 YYYY-MM-DDTHH:MM:SS.ffffffZ HOSTNAME APP-NAME PROCID MSGID [SD] MSG

Transports:
- ``udp``: RFC 5426 UDP datagrams (best-effort, stateless).
- ``tcp``: RFC 6587 TCP with ``octet-counting`` (default) or ``newline`` framing.
- ``tls``: RFC 5425 TLS 1.2+ with ``octet-counting`` (default) or ``newline``
  framing, optional custom CA file (PEM or DER), certificate verification on by
  default.

Delivery runs on a single background daemon thread fed by a bounded in-memory
queue so a slow or unreachable Syslog collector never blocks serial bridges,
CAN buses, or the web UI event loop. Standard library only.
"""
from __future__ import annotations

import collections
import datetime
import os
import re
import select
import socket
import ssl
import threading
import time
from typing import Any, Callable, Optional

from .config import SYSLOG_FACILITIES, SyslogSettings
from .engine import tls as engine_tls
from .explain import explain
from .i18n import _
from .logtext import one_line
from .notify import CLIENT_EVENTS, mask_address

# RFC 5424 Table 2 severities
SEVERITY_EMERG = 0
SEVERITY_ALERT = 1
SEVERITY_CRIT = 2
SEVERITY_ERR = 3
SEVERITY_WARNING = 4
SEVERITY_NOTICE = 5
SEVERITY_INFO = 6
SEVERITY_DEBUG = 7

# IANA documentation enterprise number (RFC 5398 / RFC 5424 §6.3.2)
SD_ID = "ser2netweb@32473"

MAX_QUEUE = 1024
UDP_MAX_BYTES = 65000
UDP_DNS_TTL_S = 60.0
CONNECT_TIMEOUT_S = 10.0
SEND_TIMEOUT_S = 10.0
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 30.0
ERROR_LOG_S = 60.0
STOP_DRAIN_S = 3.0

_ALERT_ERR = frozenset({
    "start_failed", "history_broken", "update_failed", "board_power_off", "can_alert",
})
_ALERT_WARNING = frozenset({
    "device_lost", "link_lost", "login_failed", "disk_low", "no_data",
    "peer_offline", "unit_offline", "cert_expiring", "clock_step", "safe_values",
    "content_match", "content_rule_off", "history_paused", "history_gap",
    "archive_failing", "archive_behind",
})
_AUDIT_WARNING_RE = re.compile(r"(_failed|_refused|_denied)$")
# Audit actions whose detail holds account names or sign-in identities.
_AUDIT_IDENTITY_ACTIONS = frozenset({
    "login", "logout", "login_failed", "oidc_login", "totp_enable", "totp_disable",
    "totp_failed", "first_run_setup", "password_change", "password_change_failed",
    "sessions_signout_others", "user_create", "user_role", "user_delete",
    "user_signout", "user_password_set", "user_totp_reset", "user_expired",
    "config_backup_account_remove",
})
_LOGIN_USER_RE = re.compile(r"""\buser\s+(?:'[^']*'|"[^"]*")""")
_CONTENT_LOG_RE = re.compile(r"(content rule .+?\bmatched\b[^:]*):\s*.*$")
_SYSTEM_IDENTITY_RE = re.compile(
    r"^((?:login|logout|failed login|oidc|ldap|totp|password|user\s+\w+)[^:]*):\s*.*$",
    re.IGNORECASE,
)
# Matches bracketed IPv6, IPv4-mapped IPv6, IPv4 (optional :port), and unbracketed IPv6
# (including 8-group IPv6:port). Non-IP matches (such as HH:MM:SS) pass through unchanged
# because mask_address() validates via ipaddress.ip_address().
_IP_TOKEN_RE = re.compile(
    r"\[[0-9A-Fa-f:.]+\](?::\d+)?"
    r"|(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{0,4}:){2,6}(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![0-9.])"
    r"|(?<![0-9.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![0-9.])"
    r"|(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{0,4}:){2,8}[0-9A-Fa-f]{0,5}(?![0-9A-Fa-f.]|:[0-9A-Fa-f])"
)


def _printusascii(text: str, max_len: int) -> str:
    """RFC 5424 PRINTUSASCII (%d33-126) header token, cut to max_len, or '-' when empty."""
    cleaned = "".join(ch for ch in str(text or "") if 33 <= ord(ch) <= 126)[:max_len]
    return cleaned or "-"


def _sd_name(name: str) -> str:
    """RFC 5424 SD-NAME: PRINTUSASCII excluding '=', ' ', ']', '\"', max 32 chars."""
    return "".join(
        ch for ch in str(name or "")
        if 33 <= ord(ch) <= 126 and ch not in ("=", "]", '"')
    )[:32]


def _escape_sd_value(value: str) -> str:
    """RFC 5424 §6.3.3.2 PARAM-VALUE escaping: single line, '\\', '\"', ']' escaped."""
    clean = one_line(value)
    return clean.replace("\\", "\\\\").replace('"', '\\"').replace("]", "\\]")


def _utc_timestamp(ts: Optional[float] = None) -> str:
    """RFC 5424 §6.2.3 UTC timestamp with microsecond precision."""
    now = time.time() if ts is None else ts
    dt = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def format_rfc5424(
    *,
    facility: str = "local0",
    severity: int = SEVERITY_INFO,
    timestamp: Optional[float] = None,
    hostname: str = "-",
    app_name: str = "ser2netweb",
    procid: Optional[str] = None,
    msgid: str = "-",
    sd_params: Optional[dict[str, Any]] = None,
    message: str = "",
) -> bytes:
    """Format one RFC 5424 message as UTF-8 bytes without transport framing."""
    fac = SYSLOG_FACILITIES.get(facility, 16)
    sev = max(0, min(7, int(severity)))
    pri = fac * 8 + sev
    ts_str = _utc_timestamp(timestamp)
    host_tok = _printusascii(hostname, 255)
    app_tok = _printusascii(app_name, 48)
    proc_tok = _printusascii(str(os.getpid()) if procid is None else procid, 128)
    msg_tok = _printusascii(msgid, 32)

    if sd_params:
        parts = []
        for k, v in sd_params.items():
            if v is None or v == "":
                continue
            key = _sd_name(k)
            if not key:
                continue
            parts.append(f'{key}="{_escape_sd_value(str(v))}"')
        sd = f"[{SD_ID} {' '.join(parts)}]" if parts else "-"
    else:
        sd = "-"

    body = one_line(message).strip()
    header = f"<{pri}>1 {ts_str} {host_tok} {app_tok} {proc_tok} {msg_tok} {sd}"
    line = f"{header} {body}" if body else header
    return line.encode("utf-8", errors="replace")


def frame_message(payload: bytes, transport: str, framing: str = "octet-counting") -> bytes:
    """Apply transport framing: RFC 5426 (UDP), RFC 6587 octet-counting or newline."""
    if transport == "udp":
        if len(payload) <= UDP_MAX_BYTES:
            return payload
        cut = payload[:UDP_MAX_BYTES]
        while cut and (cut[-1] & 0xC0) == 0x80:
            cut = cut[:-1]
        if cut and cut[-1] >= 0xC0:
            cut = cut[:-1]
        return cut
    if framing == "newline":
        return payload.replace(b"\n", b" ").replace(b"\r", b" ") + b"\n"
    return f"{len(payload)} ".encode("ascii") + payload


def _mask_ips_in_text(text: str) -> str:
    return _IP_TOKEN_RE.sub(lambda m: mask_address(m.group(0)), text)


def _mask_alert_detail(event: str, detail: str, extra: Optional[dict[str, Any]]) -> str:
    """Strip personal data from an alert detail when syslog.mask_personal_data is set."""
    if event in CLIENT_EVENTS:
        return mask_address(detail)
    if event == "login_failed":
        masked = _LOGIN_USER_RE.sub("user (name left out)", detail)
        return _mask_ips_in_text(masked)
    if event == "content_match":
        if extra:
            rule = str(extra.get("rule") or "")
            direction = str(extra.get("direction") or "")
            parts = [p for p in (f"rule {rule!r}" if rule else "", direction) if p]
            return "content rule matched" + (f" ({', '.join(parts)})" if parts else "")
        return "content rule matched"
    return _mask_ips_in_text(_LOGIN_USER_RE.sub("user (name left out)", detail))


def _mask_system_text(message: str) -> str:
    """Strip traffic excerpts, account identifiers, and full IPs from system log lines."""
    text = _CONTENT_LOG_RE.sub(r"\1: (excerpt omitted)", message)
    text = _SYSTEM_IDENTITY_RE.sub(r"\1: (personal data omitted)", text)
    text = _LOGIN_USER_RE.sub("user (name left out)", text)
    return _mask_ips_in_text(text)


def _audit_severity(action: str) -> int:
    if _AUDIT_WARNING_RE.search(action or ""):
        return SEVERITY_WARNING
    return SEVERITY_NOTICE


def _alert_severity(event: str) -> int:
    if event in _ALERT_ERR:
        return SEVERITY_ERR
    if event in _ALERT_WARNING:
        return SEVERITY_WARNING
    return SEVERITY_INFO


def _system_severity(msg: str) -> int:
    upper = msg.lstrip()
    if upper.startswith(("ERROR:", "ERROR ")):
        return SEVERITY_ERR
    if upper.startswith(("WARNING:", "WARNING ")):
        return SEVERITY_WARNING
    return SEVERITY_INFO


def build_tls_context(settings: SyslogSettings) -> ssl.SSLContext:
    """TLS 1.2+ client context using engine.tls (relative ca_file, PEM/DER, system CA)."""
    ctx = engine_tls.tls_context(
        server_side=False,
        ca=settings.ca_file,
        verify=settings.tls_verify,
        check_hostname=settings.tls_verify,
    )
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _open_udp(host: str, port: int, timeout: float = SEND_TIMEOUT_S) -> tuple[socket.socket, Any]:
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_DGRAM)
    if not infos:
        raise OSError(f"could not resolve {host}:{port}")
    last_err: Optional[BaseException] = None
    for af, socktype, proto, _canon, sockaddr in infos:
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(timeout)
            return sock, sockaddr
        except OSError as e:
            last_err = e
    if last_err is not None:
        raise last_err
    raise OSError(f"could not reach {host}:{port}")


def _send_udp_once(host: str, port: int, data: bytes, timeout: float = SEND_TIMEOUT_S) -> None:
    sock, sockaddr = _open_udp(host, port, timeout=timeout)
    try:
        sock.sendto(data, sockaddr)
    finally:
        sock.close()


def _open_stream(
    settings: SyslogSettings,
    connect_timeout: float = CONNECT_TIMEOUT_S,
    send_timeout: float = SEND_TIMEOUT_S,
) -> socket.socket:
    host = settings.host.strip()
    sock = socket.create_connection((host, int(settings.port)), timeout=connect_timeout)
    try:
        if settings.transport == "tls":
            ctx = build_tls_context(settings)
            sock = ctx.wrap_socket(sock, server_hostname=host)
        sock.settimeout(send_timeout)
        return sock
    except BaseException:
        sock.close()
        raise


def _stream_socket_alive(sock: socket.socket) -> bool:
    """Detect half-closed idle TCP/TLS sockets before sending to avoid silent first-frame loss."""
    try:
        readable, _, errored = select.select([sock], [], [sock], 0.0)
    except (OSError, ValueError):
        return False
    if errored:
        return False
    if not readable:
        return True
    if isinstance(sock, ssl.SSLSocket):
        prev = sock.gettimeout()
        try:
            sock.settimeout(0.0)
            for _ in range(8):
                try:
                    data = sock.recv(1)
                    return len(data) > 0
                except ssl.SSLWantReadError:
                    # Consumed a post-handshake control record (e.g. TLS 1.3 NewSessionTicket);
                    # re-check readiness in case close_notify / FIN sits right behind it.
                    r, _, err = select.select([sock], [], [sock], 0.0)
                    if err:
                        return False
                    if not r:
                        return True
            return True
        except OSError:
            return False
        finally:
            try:
                sock.settimeout(prev)
            except OSError:
                pass
    try:
        peek = sock.recv(1, socket.MSG_PEEK)
        return len(peek) > 0
    except BlockingIOError:
        return True
    except OSError:
        return False


def test_send(
    settings: SyslogSettings,
    hostname: str = "",
    instance_id: str = "",
) -> str:
    """Synchronously send one RFC 5424 test record. Returns '' on success or an error text."""
    host = settings.host.strip()
    if not host:
        return _("Syslog server host is empty.")
    port = int(settings.port)
    if not (1 <= port <= 65535):
        return _("Syslog port must be between 1 and 65535.")
    payload = format_rfc5424(
        facility=settings.facility,
        severity=SEVERITY_INFO,
        hostname=hostname or socket.gethostname(),
        app_name=settings.app_name or "ser2netweb",
        msgid="test",
        sd_params={"stream": "test", "instance": instance_id},
        message="ser2netweb syslog test message",
    )
    framed = frame_message(payload, settings.transport, settings.framing)
    try:
        if settings.transport == "udp":
            _send_udp_once(host, port, framed)
        else:
            sock = _open_stream(settings)
            try:
                sock.sendall(framed)
            finally:
                sock.close()
    except engine_tls.TlsFileError as e:
        return str(e)
    except Exception as e:
        return explain(e, "net") or str(e) or type(e).__name__
    return ""


class SyslogForwarder:
    """Non-blocking background RFC 5424 Syslog forwarder.

    Safe to call from the asyncio event loop or worker threads: ``emit_*`` never
    performs network I/O and never blocks when the collector is unreachable.
    """

    def __init__(
        self,
        settings_fn: Callable[[], SyslogSettings],
        *,
        hostname_fn: Callable[[], str] = socket.gethostname,
        instance_id_fn: Callable[[], str] = lambda: "",
        on_error: Optional[Callable[[str], None]] = None,
        max_queue: int = MAX_QUEUE,
    ) -> None:
        self._settings_fn = settings_fn
        self._hostname_fn = hostname_fn
        self._instance_id_fn = instance_id_fn
        self._on_error = on_error
        self._max_queue = max(1, int(max_queue))

        self._cond = threading.Condition()
        self._queue: collections.deque[bytes] = collections.deque()
        self._thread: Optional[threading.Thread] = None
        self._run_id = 0
        self._started = False
        self._stopping = False
        self._drain_s = STOP_DRAIN_S
        self._gen = 0

        # Live delivery metrics (read under self._cond)
        self._sent = 0
        self._failed = 0
        self._dropped = 0
        self._connected = False
        self._last_error = ""
        self._last_sent_at = 0.0
        self._last_error_logged = 0.0

    def _cfg(self) -> SyslogSettings:
        return self._settings_fn()

    def start(self) -> None:
        """Start the background worker if Syslog is enabled."""
        with self._cond:
            self._started = True
            self._stopping = False
            self._run_id += 1
            if self._cfg().enabled:
                self._ensure_thread_locked()

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        run_id = self._run_id
        t = threading.Thread(
            target=self._run, args=(run_id,), name="syslog-forwarder", daemon=True,
        )
        self._thread = t
        t.start()

    def reconfigure(self) -> None:
        """Apply updated SyslogSettings live (reconnects or stops worker as needed)."""
        with self._cond:
            self._gen += 1
            cfg = self._cfg()
            if not cfg.enabled:
                self._queue.clear()
                self._connected = False
                self._last_error = ""
            elif self._started and not self._stopping:
                self._connected = False
                self._last_error = ""
                self._ensure_thread_locked()
            self._cond.notify_all()

    def stop(self, timeout: float = STOP_DRAIN_S) -> None:
        """Drain queued messages up to ``timeout`` seconds and stop the worker thread."""
        with self._cond:
            self._stopping = True
            self._started = False
            self._drain_s = max(0.0, float(timeout))
            thread = self._thread
            self._cond.notify_all()
        if thread is not None and thread.is_alive() and timeout > 0:
            thread.join(timeout=timeout)
        with self._cond:
            if self._thread is thread:
                self._thread = None
            self._connected = False

    def status(self) -> dict[str, Any]:
        """Current delivery stats for Settings UI and Prometheus /metrics."""
        cfg = self._cfg()
        host = cfg.host.strip()
        with self._cond:
            return {
                "enabled": bool(cfg.enabled),
                "transport": cfg.transport,
                "host": host,
                "port": int(cfg.port),
                "queued": len(self._queue),
                "sent_total": self._sent,
                "failed_total": self._failed,
                "dropped_total": self._dropped,
                "connected": self._connected,
                "last_error": self._last_error,
                "last_sent_at": self._last_sent_at,
                "up": bool(cfg.enabled) and bool(host) and self._last_error == "",
            }

    def _enqueue(self, payload: bytes) -> bool:
        with self._cond:
            if self._stopping:
                return False
            if len(self._queue) >= self._max_queue:
                self._dropped += 1
                return False
            self._queue.append(payload)
            if self._started:
                self._ensure_thread_locked()
            self._cond.notify()
            return True

    def emit_audit(
        self,
        actor_ip: str,
        action: str,
        detail: str = "",
        user: str = "",
    ) -> bool:
        """Queue one audit record if Syslog is enabled and the 'audit' stream is active."""
        cfg = self._cfg()
        if not cfg.enabled or "audit" not in cfg.streams or not cfg.host.strip():
            return False
        ip = mask_address(actor_ip) if cfg.mask_personal_data else actor_ip
        who = "" if cfg.mask_personal_data else user
        if cfg.mask_personal_data and detail:
            if action in _AUDIT_IDENTITY_ACTIONS:
                msg_detail = "(personal data omitted)"
            else:
                msg_detail = _mask_ips_in_text(
                    _LOGIN_USER_RE.sub("user (name left out)", detail)
                )
        else:
            msg_detail = detail
        sd: dict[str, Any] = {
            "stream": "audit",
            "action": action,
            "instance": self._instance_id_fn(),
        }
        if ip:
            sd["ip"] = ip
        if who:
            sd["user"] = who
        by_text = f" by {who}" if who else ""
        text = f"AUDIT {ip} {action} {msg_detail}{by_text}".strip()
        payload = format_rfc5424(
            facility=cfg.facility,
            severity=_audit_severity(action),
            hostname=self._hostname_fn(),
            app_name=cfg.app_name or "ser2netweb",
            msgid="audit",
            sd_params=sd,
            message=text,
        )
        return self._enqueue(payload)

    def emit_alert(
        self,
        event: str,
        mapping: str = "",
        detail: str = "",
        extra: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Queue one alert event if Syslog is enabled and the 'alerts' stream is active."""
        cfg = self._cfg()
        if not cfg.enabled or "alerts" not in cfg.streams or not cfg.host.strip():
            return False
        msg_detail = _mask_alert_detail(event, detail, extra) if cfg.mask_personal_data else detail
        sd: dict[str, Any] = {
            "stream": "alerts",
            "event": event,
            "instance": self._instance_id_fn(),
        }
        if mapping:
            sd["mapping"] = mapping
        if extra:
            if extra.get("rule"):
                sd["rule"] = str(extra["rule"])
            if extra.get("direction"):
                sd["direction"] = str(extra["direction"])
        prefix = f"[{mapping}] " if mapping else ""
        text = f"{prefix}{event}: {msg_detail}" if msg_detail else f"{prefix}{event}"
        payload = format_rfc5424(
            facility=cfg.facility,
            severity=_alert_severity(event),
            hostname=self._hostname_fn(),
            app_name=cfg.app_name or "ser2netweb",
            msgid="alert",
            sd_params=sd,
            message=text,
        )
        return self._enqueue(payload)

    def emit_system(self, message: str) -> bool:
        """Queue one service log line if Syslog is enabled and the 'system' stream is active."""
        cfg = self._cfg()
        if not cfg.enabled or "system" not in cfg.streams or not cfg.host.strip():
            return False
        text = _mask_system_text(message) if cfg.mask_personal_data else message
        payload = format_rfc5424(
            facility=cfg.facility,
            severity=_system_severity(message),
            hostname=self._hostname_fn(),
            app_name=cfg.app_name or "ser2netweb",
            msgid="system",
            sd_params={"stream": "system", "instance": self._instance_id_fn()},
            message=text,
        )
        return self._enqueue(payload)

    def _log_error(self, message: str) -> None:
        if self._on_error is None:
            return
        now = time.monotonic()
        if now - self._last_error_logged < ERROR_LOG_S:
            return
        self._last_error_logged = now
        try:
            self._on_error(f"syslog: {message}")
        except Exception:
            pass

    def _run(self, run_id: int) -> None:
        sock: Optional[socket.socket] = None
        udp_addr: Any = None
        udp_resolved_at = 0.0
        active_gen = -1
        backoff = BACKOFF_INITIAL_S
        drain_deadline: Optional[float] = None

        def close_sock() -> None:
            nonlocal sock, udp_addr, udp_resolved_at
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
                sock = None
                udp_addr = None
                udp_resolved_at = 0.0

        try:
            while True:
                with self._cond:
                    while True:
                        if self._run_id != run_id:
                            return
                        cfg = self._cfg()
                        if active_gen != -1 and self._gen != active_gen:
                            # Close idle socket immediately on reconfigure (host/port/TLS/CA).
                            close_sock()
                            active_gen = -1
                            backoff = BACKOFF_INITIAL_S
                            self._connected = False
                        if not cfg.enabled:
                            self._queue.clear()
                            close_sock()
                            self._connected = False
                            return
                        if self._queue:
                            break
                        if self._stopping:
                            return
                        self._cond.wait(timeout=1.0)

                    if not cfg.host.strip():
                        self._queue.clear()
                        close_sock()
                        self._connected = False
                        if self._stopping:
                            return
                        continue

                    connect_t = CONNECT_TIMEOUT_S
                    send_t = SEND_TIMEOUT_S
                    if self._stopping:
                        now = time.monotonic()
                        if drain_deadline is None:
                            drain_deadline = now + self._drain_s
                        remaining = drain_deadline - now
                        if remaining <= 0:
                            return
                        connect_t = min(connect_t, remaining)
                        send_t = min(send_t, remaining)

                    payload = self._queue[0]
                    gen = self._gen

                if active_gen != gen:
                    close_sock()
                    active_gen = gen
                    backoff = BACKOFF_INITIAL_S

                framed = frame_message(payload, cfg.transport, cfg.framing)
                err = ""
                try:
                    if cfg.transport == "udp":
                        now_mono = time.monotonic()
                        if sock is None or now_mono - udp_resolved_at >= UDP_DNS_TTL_S:
                            close_sock()
                            sock, udp_addr = _open_udp(
                                cfg.host.strip(), int(cfg.port), timeout=send_t,
                            )
                            udp_resolved_at = now_mono
                        else:
                            sock.settimeout(send_t)
                        sock.sendto(framed, udp_addr)
                    else:
                        if sock is not None and not _stream_socket_alive(sock):
                            close_sock()
                        reused = sock is not None
                        for attempt in range(2):
                            if sock is None:
                                sock = _open_stream(
                                    cfg, connect_timeout=connect_t, send_timeout=send_t,
                                )
                            else:
                                sock.settimeout(send_t)
                            try:
                                sock.sendall(framed)
                                break
                            except OSError:
                                close_sock()
                                if attempt == 1 or not reused:
                                    raise
                                reused = False
                except Exception as e:
                    close_sock()
                    err = str(e) or type(e).__name__

                if not err:
                    backoff = BACKOFF_INITIAL_S
                    with self._cond:
                        if self._queue and self._queue[0] is payload:
                            self._queue.popleft()
                        self._sent += 1
                        if self._gen == gen:
                            self._connected = True
                            self._last_error = ""
                            self._last_sent_at = time.time()
                    continue

                with self._cond:
                    stale = self._gen != gen or self._run_id != run_id
                    if not stale:
                        self._failed += 1
                        self._connected = False
                        self._last_error = err
                    stopping = self._stopping or self._run_id != run_id
                if not stale:
                    self._log_error(
                        f"delivery to {cfg.transport}://{cfg.host.strip()}:{cfg.port} "
                        f"failed: {err}"
                    )
                if stopping:
                    return
                if not stale:
                    with self._cond:
                        if self._gen == gen and not self._stopping and self._run_id == run_id:
                            self._cond.wait(timeout=backoff)
                    backoff = min(backoff * 2.0, BACKOFF_MAX_S)
        finally:
            close_sock()
            with self._cond:
                if self._run_id == run_id:
                    self._connected = False
