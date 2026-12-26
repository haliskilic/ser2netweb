"""Event notifications: tell someone when a serial device disappears or comes back,
a mapping fails to start, clients come and go, a sign-in fails, the data disk is almost
full, a device sends nothing, a cluster node goes offline, a Modbus unit that a gateway
polls stops answering or answers again, a TLS certificate is about to end, the system
clock is stepped (clockwatch.py reports that itself), ser2netweb has started, or a new
release is out or this node was updated (ser2netweb/updates/service.py reports those), a
line's traffic history can't be written, has a gap or its hash chain is broken.

The Notifier watches the supervisor's status snapshot (every POLL_S seconds) and
turns state changes into events; the login route reports failed sign-ins itself. Every
DISK_CHECK_S it also looks at the data folder's free space: below storage.floor() (where
traces pause) it logs a warning and sends disk_low, once until there is room again.
A mapping with a no-data alarm (MappingOptions.no_data_alarm_s) whose open port has had
nothing from its device that long is logged and sends no_data, data_back once it talks
again (silence_events; a restart alone is no data). Cluster nodes heard from in this run that are not heard from for
cluster.PEER_TTL, and configured peers that stop answering, are logged and send
peer_offline, peer_back when they return (PeerWatch). SERVICE_STARTED_S after the start
service_started sums up which mappings run (and whether the previous run was ended by
the event loop watchdog). Once a day (certwatch.CHECK_S) the TLS certificates in use are
read: one with fewer than 30, 7 or 1 days left, or that has ended, is logged and sends
cert_expiring, once per certificate and threshold (ser2netweb/certwatch.py). Every
HISTORY_CHECK_S the traffic history of each line that records is looked at (check_history):
one that stops writing (disk full, a write error) sends history_paused, one whose gap
records say traffic was not recorded history_gap; each line's hash chain is checked
HISTORY_FIRST_VERIFY_S after the start and then every HISTORY_VERIFY_S, one line at a time,
and a broken one (also one found by a check from its History tab) sends history_broken.
An archive destination of the traffic history (ser2netweb/history/archive/) that keeps
failing sends archive_failing, a line about to drop what a destination has not got yet
archive_behind (the archive's manager reports both through emit()).
Each enabled event is sent to the configured webhook (generic JSON, Slack, Microsoft
Teams Workflows, Discord or Telegram) and/or by e-mail (SMTP), from a worker task so
a slow endpoint never holds anything up. A CAN bus's alert rules (ser2netweb/can/alerts.py)
send can_alert / can_alert_cleared through emit(), the bus's name in the mapping's place.
A mapping's content rules (ser2netweb/contentwatch.py) send content_match, with the rule's
own interval instead of ``repeat_s`` and what the generic JSON webhook gets besides
(``extra``: the rule, the direction, the time of the match, an excerpt), and
content_rule_off when one was switched off because its regular expression took too long.
The excerpt is what a device or a client sent: Slack, Discord and Teams get the content
events' text as plain text (escaped, or in a card element without Markdown), so it can't
mention anyone or show a link under another text.
The same event for the same mapping (client events: and client address; failed sign-ins:
per address) is sent at most once per ``repeat_s``, and at most MAX_PER_MINUTE messages go
out per minute, NOISY_PER_MINUTE of them client events and failed sign-ins (they also get
only NOISY_QUEUE places of the queue), so many of those don't push a lost device out. A
device or link that was lost, came back and was lost again within the interval (or the
other way round) is sent once more when the interval ends, if it is still so (_catch_up).
content_match (CONTENT_EVENTS) has a queue and a sender of its own, and
its budget is contentwatch's (NOTIFY_PER_MINUTE, shared fairly among the rules): however
many rules match, the device and link events are neither held up nor left out for them,
and content_rule_off, which is rare and must arrive, goes with them. An event left out (its
budget used up, its queue full) or that no channel took doesn't count as sent for its
repeat interval.
The client events send the client's IP address, a failed sign-in the account name and the
IP address; with ``mask_personal_data`` an address goes out only as its network and no
account name at all (mask_address, sign_in_detail).
With email_method "microsoft365" the e-mail goes through Microsoft 365 with an app
registration's access token instead of a password (mail_oauth.py).
Standard library only (urllib, smtplib).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import http.client
import ipaddress
import json
import re
import smtplib
import socket
import ssl
import time
import urllib.parse
import urllib.request
import weakref
from collections import deque
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from typing import Any, Awaitable, Callable, Optional

from . import __version__, certwatch, i18n, mail_oauth, storage, user_agent
from .config import node_name as configured_name
from .engine.cluster import PEER_TTL, peer_addr
from .engine.netguard import LogEvery
from .explain import explain
from .i18n import _
from .logtext import one_line
from .web import proxy

POLL_S = 2.0
DISK_CHECK_S = 60.0
MAX_PER_MINUTE = 20
# the events anyone who can connect may cause as often as they like get only part of that
# budget and of the queue: a lost device in the same minute is still told
NOISY_EVENTS = ("client_connected", "client_disconnected", "login_failed")
NOISY_PER_MINUTE = 15
QUEUE_MAX = 200
NOISY_QUEUE = 150
# the traffic content matches (contentwatch.py): a queue and a sender of their own; their
# budget is contentwatch's
CONTENT_EVENTS = ("content_match",)
CONTENT_QUEUE = 50
# the events whose text holds traffic (an excerpt, a pattern): never read as markup
PLAIN_EVENTS = ("content_match", "content_rule_off")
TIMEOUT_S = 10.0
MAX_KEYS = 4096  # events remembered for the repeat interval (the oldest go first)
# the events whose detail is a client's address (bridge: "ip:port", IPv6 without brackets)
CLIENT_EVENTS = ("client_connected", "client_disconnected")
# a device's and a connect-out link's two states: one held back as a repeat that is still so
# when its repeat interval is over is sent then (Notifier._catch_up)
_OTHER = {"device_lost": "device_back", "device_back": "device_lost",
          "link_lost": "link_back", "link_back": "link_lost"}
SERVICE_STARTED_S = 15.0  # after the start: the devices that open at all have opened
PEER_PROBE_S = 60.0       # a configured peer (no beacons) is asked this often ...
PEER_PROBE_MISSES = 2     # ... and is offline after this many answers missed in a row
DRAIN_S = 3.0             # at a stop, what is queued gets this long to be sent
HISTORY_CHECK_S = 30.0          # the traffic histories are looked at this often ...
HISTORY_FIRST_VERIFY_S = 600.0  # ... each line's hash chain checked this long after the start
HISTORY_VERIFY_S = 86400.0      # ... and then once a day

def title(event: str) -> str:
    """The event's name in the notification language (see Notifier.deliver)."""
    return {
        "device_lost": _("serial device lost"),
        "device_back": _("serial device back"),
        "start_failed": _("mapping failed to start"),
        "link_lost": _("connection to the remote server lost"),
        "link_back": _("connection to the remote server back"),
        "client_connected": _("client connected"),
        "client_disconnected": _("client disconnected"),
        "login_failed": _("failed sign-in"),
        "disk_low": _("data disk almost full"),
        "no_data": _("no data from the serial device"),
        "data_back": _("data from the serial device again"),
        "peer_offline": _("cluster node offline"),
        "peer_back": _("cluster node back"),
        "service_started": _("ser2netweb started"),
        "unit_offline": _("Modbus unit not answering"),
        "unit_back": _("Modbus unit answering again"),
        "cert_expiring": _("TLS certificate about to expire"),
        "clock_step": _("system clock stepped"),
        "safe_values": _("safe values written"),
        "can_alert": _("CAN bus alert"),
        "can_alert_cleared": _("CAN bus alert over"),
        "content_match": _("traffic content matched"),
        "content_rule_off": _("content rule switched off"),
        "board_power_off": _("board may be powered off"),
        "update_available": _("new ser2netweb release"),
        "update_installed": _("ser2netweb updated"),
        "update_failed": _("ser2netweb update failed"),
        "history_paused": _("traffic history not recording"),
        "history_gap": _("traffic history has a gap"),
        "history_broken": _("traffic history chain broken"),
        "archive_failing": _("archive destination failing"),
        "archive_behind": _("archive destination behind"),
        "test": _("test notification"),
    }.get(event, event)


def microsoft_note() -> str:
    """What to do about a password sign-in at Microsoft's mail servers
    (NotificationSettings.microsoft_password): in Settings, and in the log at start."""
    return _("E-mail signs in to a Microsoft mail server with a password. Microsoft 365 turns "
             "password sign-in for SMTP off by default for existing organizations, step by step "
             "from the end of January 2027; e-mail notifications then stop with a refused "
             "sign-in. What helps: send by “Microsoft 365 without a password” (with an app "
             "registration); or a Microsoft 365 admin can exempt the mailbox for a while (until "
             "31 March 2027), or use a mail relay, another mail server or a webhook.")


_LOST = ("reconnecting", "device-missing")


_SILENT = ("offline", "no reply")  # a polled unit that stopped answering (not: the port down)


def _state(st: dict) -> str:
    """The mapping's state, "opening" for one that runs but has not had its serial port open
    since it started (it is tried now, or once a client connects): a runner says "running"
    from its start on, and its `device` is empty until the port opened."""
    state = st.get("state") or ""
    return "opening" if state == "running" and st.get("device") == "" else state


def status_events(prev: dict, statuses: dict, names: dict) -> list[tuple[str, str, str, str]]:
    """Events between two status snapshots: [(event, key, mapping name, detail)].
    A mapping seen for the first time produces none, unless it is in trouble: one that
    failed at start-up (see baseline) or a new one that failed to start says so once, and
    so does one whose serial device is missing, or a connect-out link that is down. The
    device is back once its port is really open, not when the mapping was only restarted.

    A connect-out link (``link``) is lost when an attempt to connect fails while it was
    up or connecting, and back when it is up again after that: a link that is closed and
    at once connected again (a max connection time or idle timeout, the remote closing
    it) goes through "connecting", not "down", so it is not reported.

    A Modbus unit is reported when it stops answering, and again once it answers (not
    while its serial port is down: device_lost says that). A Modbus gateway that wrote
    points to their safe value (the broker, or the Sparkplug primary host, was away for
    their safe_after_s) says so once per point and outage. An older snapshot (2-tuple:
    no link, no units; 4-tuple: no safe values) still compares."""
    events = []
    for mid, st in statuses.items():
        name = names.get(mid)
        if name is None:
            continue
        old = prev.get(mid)
        state, peers = _state(st), {c.get("peer") for c in st.get("clients") or []}
        link = st.get("link") or ""
        if old is None:
            if state == "error":
                events.append(("start_failed", mid, name, st.get("last_error") or ""))
            elif state in _LOST:
                events.append(("device_lost", mid, name,
                               st.get("last_error") or st.get("device") or ""))
            if link == "down":
                events.append(("link_lost", mid, name, st.get("link_error") or ""))
            continue
        old_state, old_peers = old[0], old[1]
        old_link = old[2] if len(old) > 2 else ""
        old_units = old[3] if len(old) > 3 else {}
        device = st.get("device") or ""
        if old_state not in _LOST and state in _LOST:
            events.append(("device_lost", mid, name, st.get("last_error") or device))
        elif old_state in _LOST and state == "running":
            events.append(("device_back", mid, name, device))
        if state == "error" and old_state != "error":
            events.append(("start_failed", mid, name, st.get("last_error") or ""))
        if link == "down" and old_link in ("up", "connecting"):
            events.append(("link_lost", mid, name, st.get("link_error") or ""))
        elif link == "up" and old_link == "down":
            events.append(("link_back", mid, name, ", ".join(sorted(peers))))
        for p in sorted(peers - old_peers):
            events.append(("client_connected", f"{mid}:{_client_host(p)}", name, p))
        for p in sorted(old_peers - peers):
            events.append(("client_disconnected", f"{mid}:{_client_host(p)}", name, p))
        for unit, now in _units(st).items():
            was = old_units.get(unit)
            if now == _SILENT and was != _SILENT:
                events.append(("unit_offline", f"{mid}:unit{unit}", name, f"unit {unit}"))
            elif was == _SILENT and now[0] == "online":
                events.append(("unit_back", f"{mid}:unit{unit}", name, f"unit {unit}"))
        new = [p for p in _safe_written(st) if p not in (old[4] if len(old) > 4 else ())]
        if new:
            safe = st.get("safe") or {}
            rows = {p.get("name"): p for p in safe.get("points") or []}
            longest = max((rows[n].get("after_s") or 0 for n, _t in new), default=0)
            events.append(("safe_values", f"{mid}:safe", name, ", ".join(
                f"{n} = {_safe_text(rows[n].get('value'))}" for n, _t in new)
                + f" (no {safe.get('watching') or 'broker'} for {longest:g} s)"))
    return events


def _safe_written(st: dict) -> tuple:
    """The points a gateway wrote to their safe value in this outage: (name, when)."""
    return tuple((p.get("name"), p.get("written"))
                 for p in (st.get("safe") or {}).get("points") or [] if p.get("written"))


def _safe_text(value) -> str:
    return str(value).lower() if isinstance(value, bool) else f"{value:g}" if isinstance(
        value, float) else str(value)


def _client_host(peer: str) -> str:
    """A client's address without its port ("ip:port" -> "ip"): a client that reconnects
    comes from another port, and is still the same one for the repeat interval."""
    host, sep, port = str(peer).rpartition(":")
    return host if sep and host and port.isdigit() else str(peer)


def mask_address(text: str) -> str:
    """A client's address with personal data left out: only its network, IPv4 as /24
    ("10.0.5.x"), IPv6 as /48 ("2001:db8:5::/48"), without the port. The whole text is
    tried as an address before the part before its last ':' (a client is "[ipv6]:port"; a
    peer of an older version writes it without the brackets). Text that is no IP address
    (a host name set as a UDP mapping's reply address) is returned as it is."""
    text = str(text).strip()
    for candidate in (text, text.rpartition(":")[0]):
        try:
            ip = ipaddress.ip_address(candidate.strip("[]"))
        except ValueError:
            continue
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if isinstance(ip, ipaddress.IPv4Address):
            return ".".join(str(ip).split(".")[:3]) + ".x"
        return str(ipaddress.IPv6Network((int(ip) >> 80 << 80, 48)))
    return text


def account_names(config) -> set[str]:
    """The names of the accounts the configuration knows: its users, and the owners of its
    access tokens and assistant tokens."""
    names = {u.username for u in getattr(config, "users", ())}
    for tokens in ("personal_tokens", "assistant_tokens"):
        names |= {t.user for t in getattr(config, tokens, ())}
    return {n for n in names if n}


def sign_in_detail(settings, user: str, ip: str, source: str = "", reason: str = "") -> str:
    """The detail of a login_failed notification: "[LDAP |OIDC ]user '<name>' from <ip>"
    (an account's name, or auth.UNKNOWN_USER; "sign-in" for one that failed before it had a
    name, an SSO answer that doesn't match), then ": <reason>" when there is one. With
    settings.mask_personal_data the name is left out and the address is its network."""
    if settings.mask_personal_data:
        who, ip = "user (name left out)", mask_address(ip)
    else:
        who = f"user {user!r}" if user else "sign-in"
    text = f"{source} {who} from {ip}" if source else f"{who} from {ip}"
    return f"{text}: {reason}" if reason else text


def no_data_for(mapping, status: Optional[dict]) -> int:
    """Seconds the mapping's device has been silent, when that is past its no-data alarm
    (MappingOptions.no_data_alarm_s; reply-only: what was sent to it had no answer that
    long); 0 when it isn't (or the alarm is off, or the mapping doesn't run)."""
    limit = mapping.options.no_data_alarm_s
    if not limit or not status or status.get("state") != "running":
        return 0
    key = "reply_wait_s" if mapping.options.no_data_reply_only else "rx_idle_s"
    quiet = status.get(key)
    return int(quiet) if quiet is not None and quiet >= limit else 0


def silence_events(silent: dict, statuses: dict, mappings) -> tuple[list, dict]:
    """no_data / data_back between two looks: ([(event, key, mapping name, detail,
    mapping)], the mappings silent now: {id: the status' last_rx}). A silent one's data is
    back once its device has sent something (last_rx moved), not when its silence only
    counts from zero again: a restart, a port closed while no client is connected or opened
    again. It is forgotten when it is stopped, disabled or deleted, or its alarm is off."""
    events, now = [], {}
    for m in mappings:
        st = statuses.get(m.id)
        quiet = no_data_for(m, st)
        device = (st or {}).get("device") or m.serial.port
        last_rx = (st or {}).get("last_rx")
        if quiet:
            now[m.id] = last_rx
            if m.id not in silent:
                what = ("no answer from" if m.options.no_data_reply_only else "no data from")
                events.append(("no_data", m.id, m.name, f"{what} {device} for {quiet} s", m))
        elif m.id not in silent or not m.enabled or not m.options.no_data_alarm_s or \
                (st or {}).get("state") == "stopped":
            continue
        elif last_rx and last_rx != silent[m.id]:
            events.append(("data_back", m.id, m.name, device, m))
        else:   # (nothing came since)
            now[m.id] = silent[m.id]
    return events, now


def service_summary(mappings, statuses: dict) -> str:
    """One line on which enabled mappings run, naming (at most 10 of) those that don't."""
    enabled = [m for m in mappings if m.enabled]
    down = [m for m in enabled if (statuses.get(m.id) or {}).get("state") != "running"]
    text = (f"ser2netweb {__version__}: {len(enabled) - len(down)} of {len(enabled)} enabled "
            f"mapping(s) running")
    if down:
        parts = []
        for m in down[:10]:
            st = statuses.get(m.id) or {}
            why = st.get("last_error") or ""
            parts.append(f"{m.name} ({st.get('state') or 'stopped'}{': ' + why if why else ''})")
        text += "; not running: " + ", ".join(parts) + (
            f" and {len(down) - 10} more" if len(down) > 10 else "")
    return text


class PeerWatch:
    """The cluster nodes this node hears from. A node heard from in this run (its beacons)
    that is not heard from for cluster.PEER_TTL is offline. A configured peer that sends
    no beacons here (another network) is asked every PEER_PROBE_S while peer events are
    chosen, and is offline after PEER_PROBE_MISSES answers missed in a row (also one that
    never answered since the start). Each going offline and coming back is an event."""

    def __init__(self) -> None:
        self.heard: dict[str, tuple[float, str, str]] = {}  # id -> (when, name, address)
        self.offline: set[str] = set()
        self.misses: dict[str, int] = {}                     # configured address -> misses
        self._probed: Optional[float] = None

    def beacons(self, peers: list[dict], now: float) -> list[tuple[str, str, str, str]]:
        events = []
        for p in peers:
            pid, addr = str(p.get("id")), peer_addr(p.get("ip"), p.get("port"))
            name = str(p.get("name") or pid[:8])
            if pid in self.offline:
                self.offline.discard(pid)
                events.append(("peer_back", f"peer:{pid}", name, addr))
            # (its last beacon's time: peers() still lists it for PEER_TTL after that one)
            self.heard[pid] = (p.get("last_seen", now), name, addr)
        for pid, (when, name, addr) in self.heard.items():
            if pid not in self.offline and now - when > PEER_TTL:
                self.offline.add(pid)
                events.append(("peer_offline", f"peer:{pid}", name,
                               f"{addr}: not heard from for {PEER_TTL:g} s"))
        return events

    def forget_beacons(self) -> None:
        """No beacons are read now (auto-discovery is off): nobody is missed for that."""
        self.heard.clear()
        self.offline.clear()

    async def probe(self, cluster, now: float) -> list[tuple[str, str, str, str]]:
        if self._probed is not None and now - self._probed < PEER_PROBE_S:
            return []
        self._probed = now
        beaconing = {(p.get("ip"), p.get("port")) for p in cluster.peers()}
        targets = [t for t in cluster.manual_targets()
                   if (t["ip"], t["port"]) not in beaconing]
        answers = await asyncio.gather(*(cluster.fetch_peer(t) for t in targets),
                                       return_exceptions=True)
        events = []
        for t, answer in zip(targets, answers, strict=True):
            addr = peer_addr(t["ip"], t["port"])
            missed = self.misses.get(addr, 0)
            if isinstance(answer, dict):
                if missed >= PEER_PROBE_MISSES:
                    events.append(("peer_back", f"peer:{addr}", addr, addr))
                self.misses[addr] = 0
            else:
                self.misses[addr] = missed + 1
                if missed + 1 == PEER_PROBE_MISSES:
                    events.append(("peer_offline", f"peer:{addr}", addr,
                                   f"{addr}: no answer to {PEER_PROBE_MISSES} requests "
                                   f"{PEER_PROBE_S:g} s apart"))
        return events


def _units(st: dict) -> dict:
    return {u.get("unit"): (u.get("state"), u.get("cause") or "") for u in st.get("units") or []}


def snapshot(statuses: dict, prev: Optional[dict] = None) -> dict:
    """What status_events compares: each mapping's state, clients, connect-out link,
    polled units and the safe values written. Given the previous snapshot, a unit that had stopped answering stays so
    while it is "unknown" again (its mapping restarted, e.g. on a save), so its return is
    still reported; and so does a missing serial device while its port is not open yet."""
    snap = {}
    for mid, st in statuses.items():
        units = _units(st)
        before = (prev or {}).get(mid)
        if before is not None and len(before) > 3:
            for unit, was in before[3].items():
                if was == _SILENT and units.get(unit, ("",))[0] == "unknown":
                    units[unit] = _SILENT
        state = _state(st)
        if state == "opening" and before is not None and before[0] in _LOST:
            state = before[0]
        snap[mid] = (state, {c.get("peer") for c in st.get("clients") or []},
                     st.get("link") or "", units, _safe_written(st))
    return snap


def baseline(statuses: dict) -> dict:
    """The snapshot the watcher starts from (right after the mappings started): one that
    failed to start, whose serial device is missing or whose connect-out link is down
    already, is left out, so that this is reported (once) like a later failure."""
    return {mid: snap for mid, snap in snapshot(statuses).items()
            if snap[0] != "error" and snap[0] not in _LOST and snap[2] != "down"}


def message(event: str, mapping: str, detail: str, url: str = "",
            name: str = "") -> tuple[str, str]:
    """(title, text) of a notification; `url`: the web UI's public URL (a last line);
    `name`: this instance's name (Settings -> Admin interface), else the host name. The
    title is one line (logtext.one_line): it is the e-mail's Subject, which a line break in
    a mapping name would make invalid."""
    host = name or socket.gethostname()
    head = one_line(f"ser2netweb {host}: {mapping + ' — ' if mapping else ''}{title(event)}")
    return head, head + (f"\n{detail}" if detail else "") + (f"\n{url}" if url else "")


def slack_text(text: str) -> str:
    """`text` as Slack shows it as written: &, < and > escaped (Slack reads <!channel>,
    <@user> and <url|link> in a message). For the content events, whose excerpt is what a
    device or a client sent: it must not ping anyone or become a link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_DISCORD_MARKS = re.compile(r"([\\*_~`|\[\]()<>@:])")
_DISCORD_LINE_MARKS = re.compile(r"(?m)^(\s*)(?:([#+-])|(\d+)\.)")


def discord_text(text: str) -> str:
    """`text` as Discord shows it as written: each Markdown mark escaped with a backslash
    (no [masked](link), no **emphasis**, no heading, quote or list at a line's start, no
    <link> or <@mention> form, no :emoji:). For the content events (see slack_text)."""
    text = _DISCORD_MARKS.sub(r"\\\1", text)
    return _DISCORD_LINE_MARKS.sub(
        lambda m: m.group(1) + ("\\" + m.group(2) if m.group(2) else m.group(3) + "\\."), text)


def webhook_body(fmt: str, event: str, mapping: str, detail: str, chat_id: str = "",
                 url: str = "", name: str = "", instance_id: str = "",
                 extra: Optional[dict] = None) -> dict:
    """The webhook's message in format `fmt`. `extra`: more fields for the generic JSON
    format (content_match: the rule, the direction, the excerpt ...); the other formats
    have them in the text (the detail)."""
    head, text = message(event, mapping, detail, url, name)
    plain = event in PLAIN_EVENTS   # (its text holds traffic: never read as markup)
    if fmt == "slack":
        return {"text": slack_text(text) if plain else text}
    if fmt == "discord":  # shown as written: an @everyone or a mention in it pings no one
        if plain:   # (the title stays as it is; the rest escaped)
            first, _nl, rest = text.partition("\n")
            text = first + ("\n" + discord_text(rest) if rest else "")
        return {"content": text[:2000], "allowed_mentions": {"parse": []}}
    if fmt == "telegram":   # (no parse_mode: plain text)
        return {"chat_id": chat_id, "text": text[:4096]}
    if fmt == "teams":  # Teams "Workflows" incoming webhook: an Adaptive Card message
        # (a content event's detail as a TextRun, which has no Markdown: a TextBlock would
        # show [text](link) as a link)
        shown: dict[str, Any] = (
            {"type": "RichTextBlock", "inlines": [{"type": "TextRun", "text": detail or " "}]}
            if plain else {"type": "TextBlock", "text": detail or " ", "wrap": True})
        return {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"type": "AdaptiveCard", "version": "1.4",
                        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                        "body": [{"type": "TextBlock", "text": head, "weight": "Bolder", "wrap": True},
                                 shown]
                        + ([{"type": "TextBlock", "text": url, "wrap": True}] if url else [])}}]}
    # "node": the instance's name or the host name; "hostname" and "instance_id" (the
    # cluster id) tell instances on one host apart for a program
    body = {"event": event, "mapping": mapping, "detail": detail, "text": text,
            "node": name or socket.gethostname(), "hostname": socket.gethostname(),
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "version": __version__}
    if instance_id:
        body["instance_id"] = instance_id
    if url:  # only with a public URL (Settings -> Reverse proxy)
        body["url"] = url
    for key, value in (extra or {}).items():
        body.setdefault(key, value)   # (never in place of one of the fields above)
    return body


# what quote() leaves of a URL's path and query: RFC 3986's delimiters and "%", so an
# already percent-encoded URL stays as it is (quote() never touches letters, digits, _.-~)
_URL_SAFE = "/%:@!$&'()*+,;="


def ascii_url(url: str) -> str:
    """`url` as a request can carry it, what a browser makes of one typed with letters
    outside ASCII: the host IDNA-encoded (xn--...; DNS and TLS do that themselves, but
    the Host header would go out as Latin-1 or fail), the path and query percent-encoded
    as UTF-8 (http.client sends the request line as ASCII). An ASCII URL stays as it is.
    Done when sending: the stored URL stays as it was typed."""
    if url.isascii():
        return url
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if not host.isascii():
        host = host.encode("idna").decode("ascii")   # UnicodeError: not a host name
    netloc = f"[{host}]" if ":" in host else host     # (IPv6)
    if parts.port is not None:
        netloc += f":{parts.port}"
    if parts.username is not None:
        user = urllib.parse.quote(parts.username, safe=_URL_SAFE)
        if parts.password is not None:
            user += ":" + urllib.parse.quote(parts.password, safe=_URL_SAFE)
        netloc = f"{user}@{netloc}"
    return urllib.parse.urlunsplit((parts.scheme, netloc,
                                    urllib.parse.quote(parts.path, safe=_URL_SAFE),
                                    urllib.parse.quote(parts.query, safe=_URL_SAFE + "?"), ""))


class WebhookUrlError(ValueError):
    """The webhook's URL can't be used for a request. The text never quotes the URL (the
    library's own errors do): its path or user info may hold a token or a password."""

    def __init__(self) -> None:
        super().__init__("the webhook URL has characters that can't be sent")


def split_user_info(url: str) -> tuple[str, str]:
    """(`url` without the "user:password@" before its host, the Authorization header that
    says the same: HTTP Basic, UTF-8, what is percent-encoded decoded), or (`url`, "")."""
    scheme, sep, rest = url.partition("://")
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    info, at, _host = host.rpartition("@")
    if not at:
        return url, ""
    user, _colon, password = info.partition(":")
    both = f"{urllib.parse.unquote(user)}:{urllib.parse.unquote(password)}"
    return (f"{scheme}{sep}{rest[len(info) + 1:]}",
            "Basic " + base64.b64encode(both.encode("utf-8", "replace")).decode("ascii"))


def send_webhook(settings, event: str, mapping: str, detail: str, url: str = "",
                 name: str = "", instance_id: str = "", extra: Optional[dict] = None) -> str:
    """POST the message to the webhook. Returns a warning, or "". A redirect (301/302/303)
    is followed, as a GET without the message: some receivers answer a POST they handled
    that way, others moved (http:// to https://, a new path) and never got the message, so
    the 2xx at the end of it doesn't tell whether it arrived. A user name and password in
    the webhook's URL are sent as HTTP Basic authentication, never along a redirect.
    (``url``: the link to this ser2netweb that the message carries, not the webhook's
    address.) Raises WebhookUrlError for a URL no request can be made to."""
    target = settings.webhook_url.strip()
    # http(s) only, also when a config.json with another URL was tolerated on load
    # (NotificationSettings.validate refuses it when settings are saved)
    if not target.lower().startswith(("https://", "http://")):
        raise OSError("the webhook URL must start with https:// (or http://)")
    body = json.dumps(webhook_body(settings.webhook_format, event, mapping, detail,
                                   str(settings.telegram_chat_id), url, name,
                                   instance_id, extra)).encode()
    target, authorization = split_user_info(target)
    try:
        req = urllib.request.Request(  # noqa: S310 (http(s) only)
            ascii_url(target), data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": user_agent()})
        if authorization:
            req.add_unredirected_header("Authorization", authorization)
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310 (http(s) only)
            if r.status >= 300:
                raise OSError(f"webhook answered HTTP {r.status}")
            final = r.geturl()
    except OSError:   # (URLError, HTTPError; an ssl.SSLError may be a ValueError, too)
        raise
    except (http.client.InvalidURL, ValueError):   # (their texts quote the URL)
        raise WebhookUrlError() from None
    if final == req.full_url:
        return ""
    return (f"webhook ({settings.webhook_format}) was redirected to {_origin(final)}: if the "
            f"message didn't arrive, set the address it redirects to")


def _origin(url: str) -> str:
    """scheme://host[:port] of *url* - not its path or query, which may hold a token."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def ascii_host(host: str) -> str:
    """A host name as an address or SMTP's EHLO can carry it: one with letters outside
    ASCII (a Windows machine's may have them) IDNA-encoded, else "localhost"."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return "localhost"


def _message_id(address: str) -> str:
    """A new Message-ID in the domain of `address`, the From (given to make_msgid, which
    would look this machine's name up in the DNS otherwise)."""
    domain = parseaddr(address)[1].rpartition("@")[2]
    return make_msgid(domain=ascii_host(domain) or "localhost")


def sender(settings, name: str = "") -> str:
    """The From of a notification e-mail: the address set (ser2net@<host name> without one),
    with "ser2netweb <name>" as its display name when the instance has a name and the address
    set has none (the name is never put into the address itself)."""
    address = settings.email_from.strip() or f"ser2net@{ascii_host(socket.gethostname())}"
    shown, _addr = parseaddr(address)
    return formataddr((f"ser2netweb {name}", address)) if name and not shown else address


def send_email(settings, event: str, mapping: str, detail: str, url: str = "",
               name: str = "") -> str:
    """One message to every recipient (all of them in To:), or with
    settings.email_separately one message per recipient in the same SMTP session (only that
    recipient in To:). Returns a warning naming the recipients the server did not take it
    for while others got it, or "". Raises when nobody got it."""
    head, text = message(event, mapping, detail, url, name)
    host = socket.gethostname()
    msg = EmailMessage()
    msg["Subject"] = head
    msg["From"] = shown_from = sender(settings, name)
    msg["To"] = ", ".join(settings.recipients)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = _message_id(shown_from)
    msg["Auto-Submitted"] = "auto-generated"   # (RFC 3834: no out-of-office answers)
    # quoted-printable keeps the message 7-bit, so Turkish text and non-ASCII mapping names
    # also pass servers without 8BITMIME
    where = f"{name} ({host})" if name and name != host else host
    msg.set_content(text + "\n\n-- \n" + _("ser2netweb {0} on {1}").format(__version__, where)
                    + "\n", cte="quoted-printable")
    if getattr(settings, "microsoft365", False):   # (settings made before it)
        refused = _send_microsoft365(settings, msg)
    else:
        refused = _send_smtp(settings, msg)
    if not refused:
        return ""
    return (f"e-mail via {mail_server(settings)} was not taken for "
            + ", ".join(f"{rcpt} ({why})" for rcpt, why in refused.items()))


def mail_server(settings) -> str:
    """Where e-mail goes, for messages: "host:port", or "Microsoft 365"."""
    if getattr(settings, "microsoft365", False):
        return "Microsoft 365"
    return f"{settings.smtp_host}:{settings.smtp_port}"


def _local_name() -> Optional[str]:
    """The name for EHLO: what smtplib would say, but a name outside ASCII, which it can't
    send, encoded (None: a name without a dot; smtplib gives the address instead)."""
    fqdn = socket.getfqdn()
    return ascii_host(fqdn) if "." in fqdn else None


def _send_smtp(settings, msg: EmailMessage) -> dict[str, str]:
    """Send `msg` through the mail server that is set; the recipients it refused, with why."""
    ctx = ssl.create_default_context()
    local = _local_name()
    if settings.smtp_security == "ssl":
        smtp: smtplib.SMTP = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port,
                                             local_hostname=local, timeout=TIMEOUT_S,
                                             context=ctx)
    else:
        smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, local_hostname=local,
                            timeout=TIMEOUT_S)
    with smtp:
        if settings.smtp_security == "starttls":
            smtp.starttls(context=ctx)
        if settings.smtp_username:
            login(smtp, settings.smtp_username, settings.smtp_password)
        return _send_all(smtp, settings, msg)


def _send_microsoft365(settings, msg: EmailMessage) -> dict[str, str]:
    """Send `msg` through Microsoft 365 as the From's mailbox, with an access token in place of
    a password (mail_oauth.py); the recipients it refused, with why. A token kept from an
    earlier mail that is refused is replaced by a new one, once."""
    app = (settings.m365_tenant.strip(), settings.m365_client_id.strip(),
           settings.m365_client_secret.strip())
    while True:
        token, kept = mail_oauth.access_token(*app)
        smtp = smtplib.SMTP(mail_oauth.SMTP_HOST, mail_oauth.SMTP_PORT,
                            local_hostname=_local_name(), timeout=TIMEOUT_S)
        with smtp:
            smtp.starttls(context=ssl.create_default_context())
            try:
                mail_oauth.sign_in(smtp, mail_oauth.mailbox(settings.email_from), token)
            except smtplib.SMTPAuthenticationError:
                mail_oauth.forget(token)
                if not kept:
                    raise
                continue
            return _send_all(smtp, settings, msg)


def _send_all(smtp: smtplib.SMTP, settings, msg: EmailMessage) -> dict[str, str]:
    """`msg` to every recipient, as one message or one each (settings.email_separately)."""
    if getattr(settings, "email_separately", False):  # (settings made before it)
        return _send_separately(smtp, msg, settings.recipients)
    return {rcpt: _smtp_answer(answer)
            for rcpt, answer in (smtp.send_message(msg) or {}).items()}


def _send_separately(smtp: smtplib.SMTP, msg: EmailMessage,
                     recipients: list[str]) -> dict[str, str]:
    """Send `msg` to each recipient on its own, whatever became of the ones before; those
    that did not get it, with why. Raises when none did."""
    errors: dict[str, Exception] = {}
    for i, rcpt in enumerate(recipients):
        for header, value in (("To", rcpt), ("Message-ID", _message_id(str(msg["From"])))):
            del msg[header]
            msg[header] = value
        try:
            smtp.send_message(msg, to_addrs=[rcpt])
        except (smtplib.SMTPException, OSError) as e:
            errors[rcpt] = e
            if isinstance(e, smtplib.SMTPServerDisconnected) or \
                    not isinstance(e, smtplib.SMTPException):   # (the connection is gone)
                errors.update({rest: e for rest in recipients[i + 1:]})
                break
    if errors and set(errors) >= set(recipients):
        refusals = [e for e in errors.values() if isinstance(e, smtplib.SMTPRecipientsRefused)]
        if len(refusals) == len(errors):   # (as one message to all of them would say it)
            raise smtplib.SMTPRecipientsRefused(
                {rcpt: answer for e in refusals for rcpt, answer in e.recipients.items()})
        raise next(iter(errors.values()))
    return {rcpt: _smtp_answer(e.recipients.get(rcpt, e))
            if isinstance(e, smtplib.SMTPRecipientsRefused) else _smtp_answer(e)
            for rcpt, e in errors.items()}


def _smtp_answer(answer: Any) -> str:
    """"550 no such user": the server's answer (code, text) or an exception as text."""
    if isinstance(answer, smtplib.SMTPResponseException):
        answer = (answer.smtp_code, answer.smtp_error)
    if isinstance(answer, tuple) and len(answer) == 2:
        code, text = answer
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        return one_line(f"{code} {text}").strip()
    return one_line(str(answer)) or type(answer).__name__


def login(smtp: smtplib.SMTP, user: str, password: str) -> None:
    """smtp.login(user, password), also for a user name or password with letters outside
    ASCII: smtplib encodes those as ASCII and fails before it sends anything, so they go
    UTF-8 encoded here — AUTH PLAIN (RFC 4616), else LOGIN, else CRAM-MD5, as the server
    offers them. ASCII credentials take smtplib's own way, as before."""
    if user.isascii() and password.isascii():
        smtp.login(user, password)
        return
    smtp.ehlo_or_helo_if_needed()
    if not smtp.has_extn("auth"):
        raise smtplib.SMTPNotSupportedError("SMTP AUTH extension not supported by server.")
    offered = smtp.esmtp_features["auth"].upper().split()

    def b64(data: bytes) -> str:
        return base64.b64encode(data).decode("ascii")
    error: Optional[Exception] = None
    for mech in ("PLAIN", "LOGIN", "CRAM-MD5"):
        if mech not in offered:
            continue
        if mech == "PLAIN":
            code, resp = smtp.docmd("AUTH", "PLAIN " + b64(f"\0{user}\0{password}".encode()))
        elif mech == "LOGIN":
            code, resp = smtp.docmd("AUTH", "LOGIN " + b64(user.encode()))
            if code == 334:
                code, resp = smtp.docmd(b64(password.encode()))
        else:
            code, resp = smtp.docmd("AUTH", "CRAM-MD5")
            if code == 334:
                digest = hmac.HMAC(password.encode(), base64.b64decode(resp), "md5").hexdigest()
                code, resp = smtp.docmd(b64(f"{user} {digest}".encode()))
        if code in (235, 503):   # 503: already signed in
            return
        error = smtplib.SMTPAuthenticationError(code, resp)
    raise error or smtplib.SMTPException("No suitable authentication method found.")


class _Queued(tuple):
    """A queued event, (event, mapping, detail[, sent, channels, extra]), with its repeat
    key and when emit() took it (to forget it for the repeat interval when it is left out)."""
    key: tuple[str, str] = ("", "")
    at: float = 0.0


class Notifier:
    def __init__(self, state) -> None:
        self.state = state
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self._content_queue: asyncio.Queue = asyncio.Queue(maxsize=CONTENT_QUEUE)
        self._last: dict[tuple[str, str], float] = {}
        self._sent: deque = deque()
        self._noisy: deque = deque()    # (those of NOISY_EVENTS)
        self._full = LogEvery(state.log)   # an event left out because its queue is full
        # (one of _OTHER's pairs, key): the event queued last, and the one held back as a
        # repeat since (event, mapping, detail)
        self._told: dict[tuple[str, str], str] = {}
        self._held: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._prev: dict = {}
        self._tasks: list[asyncio.Task] = []
        self.disk_low = False      # the data disk is below storage.floor() (until room again)
        self._disk_checked: Optional[float] = None  # time.monotonic() of the last look
        # mappings past their no-data alarm (silence_events): id -> last_rx then
        self.silent: dict[str, Optional[float]] = {}
        self.peers = PeerWatch()
        self._started: Optional[float] = None  # time.monotonic() of start(); None once sent
        self._certs_checked: Optional[float] = None  # time.monotonic() of the last look
        # the traffic histories (check_history): per line key, why it does not write ("":
        # it does), its store's totals at the last look, when its chain is checked next
        self._history_checked: Optional[float] = None
        self._history_paused: dict[str, str] = {}
        # a line's store (weakly: a store closed and opened again is another) and the gap
        # totals it had at the last look
        self._history_totals: dict[str, tuple[weakref.ref, dict]] = {}
        self._history_verify_at: dict[str, float] = {}
        self._history_verifying: Optional[asyncio.Task] = None

    @property
    def settings(self):
        return self.state.config.notifications

    async def start(self) -> None:
        syslog = getattr(self.state, "syslog", None)
        if syslog is not None:   # (what its "leave out personal data" leaves out)
            syslog.names_fn = lambda: account_names(self.state.config)
        self._prev = baseline(self.state.supervisor.all_status())
        self._started = time.monotonic()
        s = self.settings
        if s.enabled and s.recipients and s.microsoft_password:
            with i18n.english():
                self.state.log(f"WARNING: notifications: {microsoft_note()} (docs/user-guide/"
                               "features.md, Notifications)")
        self._tasks = [asyncio.create_task(self._watch(), name="notify-watch"),
                       asyncio.create_task(self._worker(self._queue), name="notify-send"),
                       asyncio.create_task(self._worker(self._content_queue),
                                           name="notify-send-content")]

    async def stop(self) -> None:
        """Stop watching; what is queued (or being sent) gets DRAIN_S more to go out."""
        verifying, self._history_verifying = self._history_verifying, None
        if verifying is not None:
            verifying.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await verifying
        if self._tasks:
            watcher = self._tasks[0]
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(self._queue.join(),
                                                      self._content_queue.join()), DRAIN_S)
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks = []

    def emit(self, event: str, key: str, mapping: str, detail: str = "",
             sent: Optional[Callable[[list[str], list[str]], Awaitable[None]]] = None,
             channels: Optional[list[str]] = None, extra: Optional[dict] = None,
             repeat_s: Optional[float] = None) -> bool:
        """Queue an event if it is enabled and not a repeat; True when queued. A client
        event's address is masked here (mask_personal_data); its repeat key stays the
        address itself. `channels`: send it only to those of CHANNELS (None: to every one
        configured). `sent(tried, failed)` is awaited once the worker has tried it: the
        channels it was sent to and those that did not take it (all of them when the rate
        limit held it back). `extra`: more fields for the generic JSON webhook (see
        webhook_body); `repeat_s`: this event's repeat interval instead of the settings'
        (content_match: its rule limits it itself, 0). content_match (CONTENT_EVENTS) goes
        to a queue of its own. An event that is not queued (its queue full) doesn't count
        for its repeat interval."""
        syslog = getattr(self.state, "syslog", None)
        if syslog is not None:
            syslog.emit_alert(event, mapping=mapping, detail=detail, extra=extra)
        return self._emit(event, key, mapping, detail, sent, channels, extra, repeat_s)

    def _emit(self, event: str, key: str, mapping: str, detail: str = "",
              sent: Optional[Callable[[list[str], list[str]], Awaitable[None]]] = None,
              channels: Optional[list[str]] = None, extra: Optional[dict] = None,
              repeat_s: Optional[float] = None) -> bool:
        """emit() without the Syslog alert."""
        s = self.settings
        # (a content rule switched off also goes to whoever gets its matches: else its alerts
        # would just stop)
        if not s.enabled or (event not in s.events and not (
                event == "content_rule_off" and "content_match" in s.events) and not (
                # (a board that may be powered off: a safety notice, so it also goes where
                # a lost serial device is reported — saved event lists predate it)
                event == "board_power_off" and "device_lost" in s.events)):
            return False
        now = time.monotonic()
        last = self._last.get((event, key))
        pair = self._pair(event, key)
        if pair is not None:
            self._held.pop(pair, None)   # (this is its state now)
        if last is not None and now - last < (s.repeat_s if repeat_s is None else repeat_s):
            if pair is not None and self._told.get(pair) != event:
                self._held[pair] = (event, mapping, detail)
            return False
        if s.mask_personal_data and event in CLIENT_EVENTS:
            detail = mask_address(detail)
        item = _Queued((event, mapping, detail)
                       + ((sent, channels, extra) if sent or channels or extra else ()))
        item.key, item.at = (event, key), now
        queue = self._content_queue if event in CONTENT_EVENTS else self._queue
        try:
            if event in NOISY_EVENTS and queue.qsize() >= NOISY_QUEUE:
                raise asyncio.QueueFull
            queue.put_nowait(item)
        except asyncio.QueueFull:
            self._full(f"notifications: too many are waiting to be sent, not sent: "
                       f"{event} {mapping}".rstrip())
            return False
        if pair is not None:
            self._told[pair] = event
        self._last.pop((event, key), None)  # added at the end: in the order of their times
        self._last[(event, key)] = now
        while len(self._last) > MAX_KEYS:
            del self._last[next(iter(self._last))]
        return True

    @staticmethod
    def _pair(event: str, key: str) -> Optional[tuple[str, str]]:
        other = _OTHER.get(event)
        return None if other is None else (min(event, other), key)

    def _catch_up(self, statuses: dict, names: dict) -> None:
        """A device or link lost (or back) again within its repeat interval was held back:
        once that is over, it is sent if it is still so, so the last message about it says
        how it is."""
        for pair, (event, name, detail) in list(self._held.items()):
            key = pair[1]
            last, st = self._last.get((event, key)), statuses.get(key) or {}
            if last is not None and time.monotonic() - last < self.settings.repeat_s:
                continue
            del self._held[pair]
            still = {"device_lost": _state(st) in _LOST, "device_back": _state(st) == "running",
                     "link_lost": st.get("link") == "down", "link_back": st.get("link") == "up"}
            if key in names and still[event]:
                self._emit(event, key, name, detail)
        for pair in [p for p in self._told if p[1] not in names]:   # (a mapping that is gone)
            del self._told[pair]

    def _forget_expired(self) -> None:
        """Drop the events sent longer than repeat_s ago: they can't hold a repeat back
        any more (a client event is kept per address, a failed sign-in per IP)."""
        cutoff = time.monotonic() - self.settings.repeat_s
        while self._last:
            key, when = next(iter(self._last.items()))
            if when > cutoff:
                break
            del self._last[key]

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(POLL_S)
            try:
                self._forget_expired()
                statuses = self.state.supervisor.all_status()
                names = {m.id: m.name for m in self.state.config.mappings}
                for event, key, name, detail in status_events(self._prev, statuses, names):
                    self.emit(event, key, name, detail)
                self._prev = snapshot(statuses, self._prev)
                self._catch_up(statuses, names)
                self.check_silence(statuses)
                now = time.monotonic()
                if self._disk_checked is None or now - self._disk_checked >= DISK_CHECK_S:
                    self._disk_checked = now
                    await self.check_disk()
                await self.check_peers()
                self.check_started(statuses)
                if self._certs_checked is None or now - self._certs_checked >= certwatch.CHECK_S:
                    self._certs_checked = now
                    await self.check_certificates()
                if self._history_checked is None or now - self._history_checked >= HISTORY_CHECK_S:
                    self._history_checked = now
                    self.check_history(now)
            except Exception as e:  # never let the watcher die
                self.state.log(f"notifications: watcher error: {e}")

    def check_silence(self, statuses: dict) -> None:
        """A mapping's device past its no-data alarm, and talking again: logged (all.log
        and the mapping's log) and sent (no_data / data_back)."""
        events, self.silent = silence_events(self.silent, statuses,
                                             self.state.config.mappings)
        for event, key, name, detail, m in events:
            line = (f"{detail} (no-data alarm: {m.options.no_data_alarm_s} s)"
                    if event == "no_data" else f"data from {detail} again")
            maker = getattr(self.state, "make_mapping_logger", None)
            if maker is not None:
                maker(m)(line)
            else:
                self.state.log(f"[{name}] {line}")
            self.emit(event, key, name, detail)

    async def check_peers(self) -> None:
        """Cluster nodes going offline and coming back (PeerWatch): logged and sent."""
        cluster = getattr(self.state, "cluster", None)
        if cluster is None or not cluster.cluster.active:
            if self.peers.heard or self.peers.misses:   # (switched off: afresh once it is on)
                self.peers = PeerWatch()
            return
        events = []
        if getattr(cluster.cluster, "discovery", True):
            events = self.peers.beacons(cluster.peers(), time.monotonic())
        else:
            self.peers.forget_beacons()
        s = self.settings
        syslog_cfg = getattr(self.state.config, "syslog", None)
        syslog_alerts = bool(getattr(syslog_cfg, "enabled", False)) and (
            "alerts" in getattr(syslog_cfg, "streams", ()))
        if (s.enabled and {"peer_offline", "peer_back"} & set(s.events)) or syslog_alerts:
            events += await self.peers.probe(cluster, time.monotonic())
        for event, key, name, detail in events:
            self.state.log(f"cluster: node {name!r} "
                           f"{'offline' if event == 'peer_offline' else 'back'}: {detail}")
            self.emit(event, key, name, detail)

    def check_started(self, statuses: dict) -> None:
        """SERVICE_STARTED_S after the start: which mappings run, logged and sent once."""
        if self._started is None or time.monotonic() - self._started < SERVICE_STARTED_S:
            return
        self._started = None
        detail = service_summary(self.state.config.mappings, statuses)
        hang = getattr(self.state, "previous_hang", "")
        self.state.log(f"start-up: {detail}")
        if hang:
            detail += "\n" + hang.removeprefix("WARNING: ")
        self.emit("service_started", "service", "", detail)

    def check_history(self, now: Optional[float] = None) -> None:
        """The traffic history of each line that records (see the module docstring): a
        store that stops writing sends history_paused (once until it writes again), new gap
        records are logged and send history_gap; a line whose chain check is due has it checked in a task of
        its own (one at a time), and a broken chain sends history_broken."""
        history = getattr(self.state, "history", None)
        if history is None:
            return
        now = time.monotonic() if now is None else now
        due = []
        for n, (key, (_kind, label, _settings)) in enumerate(history.present().items()):
            st = history.store(key)
            if st is None:
                continue
            u = st.usage()
            paused = str(u.get("paused") or "")
            if paused and not self._history_paused.get(key):
                self.emit("history_paused", key, label,
                          f"the traffic history of {label} ({key}) is not written: "
                          f"{u.get('error') or paused}")
            self._history_paused[key] = paused
            totals = dict(u.get("totals") or {})
            seen = self._history_totals.get(key)
            # (a store first seen counts from 0: the gaps it wrote before this look, as
            # the torn tail of a crash written at its start, are sent too)
            before = seen[1] if seen is not None and seen[0]() is st else {}
            if totals.get("gaps", 0) > before.get("gaps", 0):
                lost = ", ".join(f"{totals.get(unit, 0) - before.get(unit, 0)} {unit}"
                                 for unit in ("bytes", "frames", "records")
                                 if totals.get(unit, 0) > before.get(unit, 0))
                text = (f"the traffic history of {label} ({key}) has a gap: "
                        f"{lost or 'traffic'} not recorded")
                self.state.log(f"WARNING: {text}")
                self.emit("history_gap", key, label, text)
            self._history_totals[key] = (weakref.ref(st), totals)
            at = self._history_verify_at.setdefault(key, now + HISTORY_FIRST_VERIFY_S + 60 * n)
            if now >= at:
                due.append((at, key, label))
        busy = self._history_verifying is not None and not self._history_verifying.done()
        if due and not busy:
            _at, key, label = min(due)
            self._history_verify_at[key] = now + HISTORY_VERIFY_S
            self._history_verifying = asyncio.create_task(self._verify_history(key, label),
                                                          name=f"history-verify:{key}")

    async def _verify_history(self, key: str, label: str) -> None:
        try:
            result = await self.state.history.verify(key)
        except Exception as e:  # (the next day tries again)
            self.state.log(f"history {key}: the hash chain could not be checked: {e!r}")
            return
        if result.get("status") == "broken":
            text = (f"the traffic history of {label} ({key}): the hash chain is broken at "
                    f"segment {result.get('broken_at')}: {result.get('problem', '')}")
            self.state.log(f"WARNING: {text}")
            self.emit("history_broken", key, label, text)

    async def check_certificates(self) -> None:
        """The TLS certificates in use past a threshold (certwatch.CertWatch.check): logged
        and sent (cert_expiring), once per certificate and threshold."""
        watch = getattr(self.state, "certwatch", None)
        if watch is not None:
            await watch.check(self.emit)

    async def check_disk(self) -> None:
        """Look at the data folder's free space: going below storage.floor() is logged and
        sends disk_low; having FREE_RESUME times the floor again is logged."""
        found = await asyncio.to_thread(storage.space, self.state.data_dir)
        if found is None:
            return
        free, total = found
        need = storage.floor(total)
        text = (f"{storage.mb(free)} free of {storage.mb(total)} on the disk of "
                f"{self.state.data_dir}; traces pause below {storage.mb(need)}")
        if not self.disk_low and free < need:
            self.disk_low = True
            self.state.log(f"WARNING: the data disk is almost full: {text}")
            self.emit("disk_low", "data", "", text)
        elif self.disk_low and free >= need * storage.FREE_RESUME:
            self.disk_low = False
            self.state.log(f"the data disk has room again: {text}")

    async def _worker(self, queue: Optional[asyncio.Queue] = None) -> None:
        """Send what `queue` gets (the device and link events' queue, or the content
        events')."""
        queue = self._queue if queue is None else queue
        while True:
            # (event, mapping, detail[, sent, channels, extra]): see emit
            item = await queue.get()
            event, mapping, detail, *after = item
            sent, channels, extra = (after + [None, None, None])[:3]
            try:
                tried, failed = await self._send(event, mapping, detail, channels, extra,
                                                 queued=item)
                if sent is not None:
                    try:
                        await sent(tried, failed)
                    except Exception as e:  # (its own: never the worker's end)
                        self.state.log(f"notifications: after {event}: {e}")
            finally:
                queue.task_done()

    async def _send(self, event: str, mapping: str, detail: str,
                    channels: Optional[list[str]] = None,
                    extra: Optional[dict] = None,
                    queued: Any = None) -> tuple[list[str], list[str]]:
        """Send one event now, to `channels` (None: every one configured); the channels
        it was sent to and those that did not take it (each failure is logged). One left
        out for the rate limit (MAX_PER_MINUTE; content_match: contentwatch's budget), or
        that no channel took, doesn't count for its repeat interval (`queued`: emit's
        item)."""
        tried = [c for c in configured_channels(self.settings)
                 if channels is None or c in channels]
        now = time.monotonic()
        for times in (self._sent, self._noisy):
            while times and now - times[0] > 60:
                times.popleft()
        if event not in CONTENT_EVENTS:   # (content_match: contentwatch keeps its budget)
            noisy = event in NOISY_EVENTS
            if len(self._sent) >= MAX_PER_MINUTE or (
                    noisy and len(self._noisy) >= NOISY_PER_MINUTE):
                rule = f" rule {extra['rule']!r}" if extra and "rule" in extra else ""
                limit = (f"{NOISY_PER_MINUTE}/min for client and sign-in events"
                         if len(self._sent) < MAX_PER_MINUTE else f"{MAX_PER_MINUTE}/min")
                self.state.log(f"notifications: rate limit ({limit}), "
                               f"not sent: {event} {mapping}{rule}")
                self._not_sent(queued)
                return tried, tried
            self._sent.append(now)
            if noisy:
                self._noisy.append(now)
        warnings: list[str] = []
        # (channels and extra only when there are some: a deliver of its own, a test's,
        # need not know them)
        more: dict[str, Any] = {}
        if channels is not None:
            more["channels"] = channels
        if extra:
            more["extra"] = extra
        errors = await self.deliver(event, mapping, detail, warnings=warnings, **more)
        what = f"{event}, mapping {mapping!r}" if mapping else event
        for err in [str(e) for e in errors] + warnings:
            self.state.log(f"notifications: {err} ({what})")
        failed = [f.channel for f in errors]
        if tried and set(failed) >= set(tried):   # (nobody got it)
            self._not_sent(queued)
        return tried, failed

    def _not_sent(self, queued: Any) -> None:
        """An event (emit's item) that reached nobody doesn't count for its repeat interval."""
        key = getattr(queued, "key", None)
        if key is not None and self._last.get(key) == getattr(queued, "at", None):
            del self._last[key]

    async def deliver(self, event: str, mapping: str, detail: str,
                      settings=None, warnings: Optional[list] = None,
                      channels: Optional[list[str]] = None,
                      extra: Optional[dict] = None) -> list["Failure"]:
        """Send to every configured channel now; returns the channels that failed (empty
        = all sent), and adds to *warnings* what was sent but may not have arrived (a
        redirected webhook, recipients the mail server refused). Messages are in the UI's default language (Settings -> Web UI
        access), or English when that is "the browser's" (the test message too: an empty
        detail gives its text in that language), name the instance by its name (Settings ->
        Admin interface) or else the host name, and end with the UI's public URL when one is
        set (Settings -> Reverse proxy). `channels`: only those of CHANNELS (None: every
        one); `extra`: more fields for the generic JSON webhook."""
        s = settings or self.settings
        token = i18n.set_language(self.state.config.admin_ui.language)
        try:
            if event == "test" and not detail:
                detail = _("If you can read this, ser2netweb can reach you.")
            return await self._deliver(s, event, mapping, detail,
                                       [] if warnings is None else warnings, channels, extra)
        finally:
            i18n.reset(token)

    async def _deliver(self, s, event: str, mapping: str, detail: str,
                       warnings: list, channels: Optional[list[str]] = None,
                       extra: Optional[dict] = None) -> list["Failure"]:
        """The channels at the same time: a webhook that doesn't answer (TIMEOUT_S, or longer
        for a slow name lookup) doesn't hold up the e-mail of the same event."""
        cfg = self.state.config
        url = proxy.public_url(cfg.admin_ui)
        name = configured_name(cfg.admin_ui)   # '' = the host name
        use = configured_channels(s) if channels is None else [
            c for c in configured_channels(s) if c in channels]

        async def webhook() -> str:
            more: dict[str, Any] = {"extra": extra} if extra else {}   # (only then)
            return await asyncio.to_thread(send_webhook, s, event, mapping, detail, url,
                                           name=name, instance_id=cfg.instance_id, **more)

        async def e_mail() -> str:
            return await asyncio.to_thread(send_email, s, event, mapping, detail, url, name=name)
        senders = {"webhook": webhook, "e-mail": e_mail}
        results = await asyncio.gather(*(senders[c]() for c in use), return_exceptions=True)
        errors = []
        for channel, result in zip(use, results, strict=True):
            if isinstance(result, Exception):
                errors.append(
                    Failure("webhook", s.webhook_format, result, s.webhook_url.strip())
                    if channel == "webhook" else
                    Failure("e-mail", mail_server(s), result,
                            "" if s.microsoft365 else s.smtp_username + s.smtp_password,
                            microsoft365=s.microsoft365))
            elif isinstance(result, BaseException):
                raise result
            elif result:
                warnings.append(result)
        return errors


CHANNELS = ("webhook", "e-mail")  # (as Failure.channel names them)


def configured_channels(s) -> list[str]:
    """The CHANNELS notification settings `s` send to: the webhook when it has a URL,
    e-mail when it has recipients."""
    return [c for c, on in (("webhook", bool(s.webhook_url.strip())),
                            ("e-mail", bool(s.recipients))) if on]


class Failure:
    """A channel a notification did not reach: str() is the English line for the log,
    shown() the message for the page, in its language."""

    def __init__(self, channel: str, where: str, error: BaseException, sent: str = "",
                 microsoft365: bool = False):
        self.channel, self.where, self.error = channel, where, error
        self.microsoft365 = microsoft365
        self.non_ascii = not sent.isascii()   # in the URL / the user name or password

    def __str__(self) -> str:
        if self.channel == "webhook":
            return f"webhook ({self.where}) failed: {_reason(self.error)}"
        return f"e-mail via {self.where} failed: {_reason(self.error)}"

    def shown(self) -> str:
        e = self.error
        if isinstance(e, (UnicodeError, WebhookUrlError)):
            why = (_("the webhook URL has characters that can't be sent") if self.channel == "webhook"
                   else _("the user name or password has characters that can't be sent")
                   if self.non_ascii else
                   _("the sender address has characters that can't be sent"))
        elif isinstance(e, mail_oauth.TokenError):
            why = e.shown()
        elif self.microsoft365 and isinstance(e, smtplib.SMTPAuthenticationError):
            why = mail_oauth.refused_text(e)
        elif isinstance(e, smtplib.SMTPAuthenticationError):
            why = _("the server did not accept the user name or password (SMTP {0})").format(
                e.smtp_code)
            if self.non_ascii:
                why += " " + _("— they have letters outside ASCII, which some servers don't take")
        elif (isinstance(e, smtplib.SMTPNotSupportedError) and "AUTH" in str(e)
              and not self.microsoft365):
            why = _("the server offers no sign-in (SMTP AUTH): leave the user name empty")
        elif isinstance(e, smtplib.SMTPNotSupportedError) and "STARTTLS" in str(e):
            why = _("the server does not offer STARTTLS: choose another security setting")
        else:
            why = explain(e, "net") or _reason(e)
        if self.channel == "webhook":
            return _("Webhook ({0}) failed: {1}").format(self.where, why)
        return _("E-mail via {0} failed: {1}").format(self.where, why)


def _reason(e: BaseException) -> str:
    code = getattr(e, "code", None)
    reason: Optional[object] = getattr(e, "reason", None)
    text = str(reason or e) or type(e).__name__
    return f"HTTP {code} {text}" if isinstance(code, int) else text
