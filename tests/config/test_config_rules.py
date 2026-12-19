"""The rules validate() / validate_input() / problem() hold a configuration to, section by
section, with the message each refusal gives; and a seeded fuzz of the readers.

Checked here (in-process, no server):
  * a serial port's parity, stop bits, flow control, RTS/DTR and RS-485 with RTS/CTS;
  * a network side's mode, protocol, connect-out target, queue size, RFC 2217 and TLS
    combinations; UDP reply addresses, targets and the helpers the engine uses for them;
  * MQTT (base topic, port, QoS, format, Sparkplug IDs), Modbus poll points (interval,
    duplicates, dtype, writes) and the mapping-level rules joining them;
  * LDAP / OIDC default roles, cluster peers and discovery, notifications (webhook, SMTP,
    repeat), update sources, fleet nodes, archive destinations, traffic history sizes,
    port pools, access tokens, the admin UI's language;
  * a seeded fuzz: random JSON shaped like a mapping or a config.json is either read (and
    then validate() raises ConfigError or nothing) or refused with ConfigError and a
    message — never another exception.

Run: python3 tests/config/test_config_rules.py
"""
import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import config as C
from ser2netweb.config import (AppConfig, ArchiveDestination, ArchiveSettings,
                               ClusterSettings, ConfigError, FleetNode, FleetSettings,
                               HistorySettings, LdapSettings, MappingConfig, ModbusPoint,
                               ModbusPoll, MqttSettings, NetworkSettings,
                               NotificationSettings, OidcSettings, SerialSettings,
                               UpdateSettings, UpdateSource)

SHA = "ab" * 32
NODE_ID = "0123456789abcdef"


def refused(check, needle: str) -> str:
    """check() raises ConfigError whose text holds `needle`; that text."""
    try:
        check()
    except ConfigError as e:
        assert needle in str(e), f"wrong error {str(e)!r}, wanted {needle!r}"
        return str(e)
    raise AssertionError(f"accepted, but should be refused with {needle!r}")


def net_mapping(**network):
    net = {"mode": "server", "bind_ip": "127.0.0.1", "port": 4001}
    net.update(network)
    return MappingConfig.from_dict({"name": "m", "serial": {"port": "/dev/ttyS9"},
                                    "network": net})


def test_serial_rules():
    for over, needle in (({"parity": "X"}, "Parity must be one of N, E, O"),
                         ({"stopbits": 3}, "Stop bits must be one of"),
                         ({"flowcontrol": "magic"}, "Flow control must be one of"),
                         ({"rts_on_open": "maybe"}, "RTS/DTR on open must be on|off|keep"),
                         ({"dtr_on_open": "1"}, "RTS/DTR on open must be on|off|keep")):
        s = SerialSettings.from_dict({"port": "/dev/ttyS0", **over})
        refused(s.validate, needle)
        # the same rule holds through the mapping (it validates its serial side)
        m = MappingConfig.from_dict({"name": "m", "serial": {"port": "/dev/ttyS0", **over}})
        refused(m.validate, needle)
    s = SerialSettings.from_dict({"port": "/dev/ttyS0", "flowcontrol": "rtscts",
                                  "advanced": {"rs485_enabled": True}})
    refused(s.validate, "RS-485 RTS toggling conflicts with RTS/CTS flow control")
    s.flowcontrol = "none"
    s.validate()
    # what an identity shows: VID:PID [serial] @ location, '*' for what is not set
    assert C.identity_text({"vid": "0403", "serial_number": "A1", "location": "1-1.2"}) == \
        "0403:* [A1] @ 1-1.2"
    assert C.identity_text("not a dict") == "*:*"
    print("serial: parity, stop bits, flow control, RTS/DTR, RS-485 vs RTS/CTS refused  OK")


def test_network_rules():
    cases = (
        ({"mode": "listen"}, "Network mode must be one of server, client, udp"),
        ({"protocol": "ssh"}, "Protocol must be one of raw, telnet, rfc2217, modbus"),
        ({"mode": "client", "remote_host": " "}, "Connect-out mode requires a remote host"),
        ({"mode": "client", "remote_host": "10.0.0.1", "remote_port": 0},
         "Remote port must be between 1 and 65535"),
        ({"mode": "client", "remote_host": "10.0.0.1", "remote_port": 70000},
         "Remote port must be between 1 and 65535"),
        ({"client_queue_max": 8}, "Client queue size must be an integer >= 16"),
        ({"mode": "udp", "protocol": "rfc2217"}, "RFC2217 requires a TCP"),
        ({"protocol": "rfc2217", "max_connections": 2}, "Set Max connections = 1"),
        ({"mode": "udp", "tls": True, "tls_cert": "c.pem", "tls_key": "k.pem"},
         "TLS is not applicable to UDP mappings"),
    )
    for over, needle in cases:
        m = net_mapping(**over)
        refused(m.network.validate, needle)
        refused(m.validate, needle)
    # the same values are fine where they belong
    net_mapping(mode="client", remote_host="10.0.0.1", remote_port=4001).validate()
    net_mapping(protocol="rfc2217", max_connections=1).validate()
    print("network: mode, protocol, connect-out target, queue size, RFC 2217, TLS on UDP  OK")


def test_udp_helpers():
    m = net_mapping(mode="udp", udp_peer_host="0.0.0.0", udp_peer_port=5000)
    try:
        C.udp_peer_address(m.network)
        raise AssertionError("an unspecified reply address was taken")
    except ValueError as e:
        assert "is not a host's address" in str(e), e
    m = net_mapping(mode="udp", udp_peer_host="10.0.0.9", udp_peer_port=0)
    try:
        C.udp_peer_address(m.network)
        raise AssertionError("reply port 0 was taken")
    except ValueError as e:
        assert "UDP reply port 0 is not between 1 and 65535" in str(e), e
    m.network.udp_peer_port = 5001
    assert C.udp_peer_address(m.network) == ("10.0.0.9", 5001)
    net = NetworkSettings(mode="udp")
    net.udp_targets = "10.0.0.1:5000"  # a model built in code: no list
    try:
        C.udp_targets(net)
        raise AssertionError("a text was taken as the target list")
    except ValueError as e:
        assert "udp_targets is not a list" in str(e), e
    net.udp_targets = ["10.0.0.1:5000", "10.0.0.1:5000", "[fd00::1]:7"]
    assert C.udp_targets(net) == [("10.0.0.1", 5000), ("fd00::1", 7)]
    # normalize_cidr: the bare wildcards mean every client
    assert C.normalize_cidr(" :: ") == "::/0" and C.normalize_cidr("0.0.0.0") == "0.0.0.0/0"
    assert C.normalize_cidr("10.0.0.0/8") == "10.0.0.0/8"
    print("UDP: reply address / port, the target list, wildcard allow entries  OK")


def test_udp_edit_rules():
    """validate_input's UDP rules with a bind IP that is no address (validate() names that
    one): the family checks still give a clear refusal, never a crash."""
    m = net_mapping(mode="udp", bind_ip="not-an-ip", udp_peer_host="10.0.0.9",
                    udp_peer_port=5000)
    refused(m.validate_input, "is IPv4, but the mapping listens on an IPv6 address")
    m = net_mapping(mode="udp", bind_ip="not-an-ip", udp_targets=["10.0.0.9:5000"])
    refused(m.validate_input, "UDP target 10.0.0.9:5000 is IPv4, but the mapping listens on "
                              "not-an-ip")
    refused(m.validate, "Invalid bind IP: 'not-an-ip'")  # (validate(): the bind IP itself)
    m = net_mapping(mode="udp")
    m.network.udp_targets = "10.0.0.9:5000"  # a model built in code
    refused(m.validate_input, "The UDP targets must be a list of IP:port entries")
    print("UDP edits: reply address and targets next to a bind IP that is none; no list  OK")


def test_sharing_edit_rules():
    """The writer list and the connect-out targets of a model built in code that are no
    lists: refused by an edit with their own message."""
    m = net_mapping()
    m.network.writer_client_ips = "10.0.0.1"
    refused(m.validate_input, "The writer client IPs must be a list of IPs / CIDRs")
    m = net_mapping(mode="client", remote_host="10.0.0.1", remote_port=4001)
    m.network.remote_targets = "10.0.0.2:4001"
    refused(m.validate_input, "The other connect-out targets must be a list of host:port")
    m.network.remote_targets = ["10.0.0.2:4001"]
    m.validate_input()
    # poll_bytes: what is no text is refused (a stored one: the poll is off)
    try:
        C.poll_bytes(5)
        raise AssertionError("a number was read as poll bytes")
    except ValueError as e:
        assert str(e) == "not text"
    assert C.poll_bytes(r"AT\r\n\x00") == b"AT\r\n\x00"
    print("edits: a writer list / connect-out targets that are no lists; poll bytes  OK")


def test_mqtt_rules():
    base = {"enabled": True, "host": "broker", "base_topic": "plant"}
    cases = (({"base_topic": "  "}, "MQTT is enabled but no base topic is set"),
             ({"port": 0}, "MQTT port must be between 1 and 65535"),
             ({"qos": 3}, "MQTT QoS must be 0, 1 or 2"),
             ({"payload_format": "xml"}, "MQTT payload format must be one of plain, sparkplug_b"),
             ({"payload_format": "sparkplug_b", "sparkplug_group_id": "a/b"},
              "Sparkplug group ID must not contain '/', '+' or '#'"),
             ({"payload_format": "sparkplug_b", "sparkplug_node_id": "n#1",
               "sparkplug_group_id": "g"},
              "Sparkplug edge node ID must not contain"),
             ({"payload_format": "sparkplug_b", "sparkplug_group_id": " "},
              "Sparkplug B needs a group ID"))
    for over, needle in cases:
        refused(MqttSettings.from_dict({**base, **over}).validate, needle)
    MqttSettings.from_dict({**base, "enabled": False, "port": 0}).validate()  # off: unchecked
    # Sparkplug B without poll points: the mapping refuses it
    m = MappingConfig.from_dict({"name": "m", "serial": {"port": "/dev/ttyS1"},
                                 "network": {"bind_ip": "127.0.0.1", "port": 4001},
                                 "mqtt": {**base, "payload_format": "sparkplug_b",
                                          "sparkplug_group_id": "g"}})
    refused(m.validate, "Sparkplug B publishes Modbus poll points")
    print("MQTT: base topic, port, QoS, payload format, Sparkplug IDs, Sparkplug w/o points  OK")


def point(**over):
    d = {"name": "p", "unit": 1, "fn": 3, "address": 0, "dtype": "uint16"}
    d.update(over)
    return ModbusPoint.from_dict(d)


def test_modbus_poll_rules():
    refused(ModbusPoll(interval_s=0, points=[point()]).validate,
            "Modbus poll interval must be > 0 seconds")
    refused(ModbusPoll(interval_s=float("inf"), points=[point()]).validate,
            "Modbus poll interval must be > 0 seconds")
    refused(ModbusPoll(points=[point(name="a"), point(name="a")]).validate,
            "Duplicate Modbus poll point name: 'a'")
    p = point()
    p.writable = "yes"  # a model built in code
    refused(ModbusPoll(points=[p]).validate, "Point 'p': writable must be true or false")
    refused(ModbusPoll(points=[point(dtype="decimal")]).validate,
            "Point 'p': dtype must be one of uint16")
    refused(ModbusPoll(points=[point(fn=4, writable=True)]).validate,
            "only coils (fn 1) and holding registers (fn 3) can be written")
    # validate_input: what validate() leaves alone
    p = point()
    p.scale = float("nan")
    refused(ModbusPoll(points=[p]).validate_input, "Point 'p': scale must be a number (0 or 1")
    p = point()
    p.writable = 1
    refused(ModbusPoll(points=[p]).validate_input, "Point 'p': writable must be true or false")
    ModbusPoll(points=[point(fn=3, writable=True)]).validate()
    # a Modbus gateway's response timeout read from what config.json may hold
    opts = C.MappingOptions()
    for raw, want in (("2.5", 2.5), ("soon", C.MODBUS_TIMEOUT_DEFAULT_S), (0, 1.0), (-3, 1.0),
                      (10 ** 9, float(C.MAX_TIMER_S))):
        opts.modbus_response_timeout_s = raw
        assert C.modbus_response_timeout(opts) == want, (raw, C.modbus_response_timeout(opts))
    print("Modbus poll: interval, duplicate names, writable, dtype, writes on fn 4, scale; "
          "the response timeout as stored  OK")


def test_mapping_rules():
    m = MappingConfig.from_dict({"name": "b", "kind": "serialbridge",
                                 "serial": {"port": "/dev/ttyS1"},
                                 "serial_b": {"port": "/dev/ttyS1"}})
    refused(m.validate, "Serial-to-serial bridge needs two different ports")
    m.serial_b.port = "/dev/ttyS2"
    m.validate()
    # priority client entries that are no address are left out, and said so
    m = net_mapping(priority_client_ips=["10.0.0.0/8", "nonsense"])
    said = m.ignored_settings()
    assert any("High-priority client IPs" in s and "nonsense" in s for s in said), said
    # legacy timers: text, garbage, negative, huge
    for raw, want in (("30", 30), ("2.5", 2.5), ("soon", 0), (-1, 0), (float("inf"), 0),
                      (10 ** 12, C.MAX_TIMER_S)):
        assert C._legacy_seconds(raw) == want, (raw, C._legacy_seconds(raw))
    print("mapping: a bridge on one port, high-priority entries left out, legacy timers  OK")


def test_mqtt_topic_clash_messages():
    """A gateway whose two points publish to one topic: the start-up warning names the
    other point's topic; mqtt_warnings never raises for a model it can't compare."""
    m = MappingConfig.from_dict({
        "name": "gw", "serial": {"port": "/dev/ttyS3"},
        "network": {"protocol": "modbus", "bind_ip": "127.0.0.1", "port": 5020},
        "mqtt": {"enabled": True, "host": "broker", "base_topic": "plant"},
        "modbus_poll": {"points": [{"name": "t", "unit": 1, "fn": 3, "address": 0},
                                   {"name": "t", "unit": 1, "fn": 3, "address": 1}]}})
    lines = C.mqtt_warnings(m, [m])
    assert lines and "is already the topic of point 't'" in lines[0], lines
    # a hand-made model with a point that is none: nothing to compare, no exception
    broken = MappingConfig.from_dict({
        "name": "gw2", "serial": {"port": "/dev/ttyS4"},
        "network": {"protocol": "modbus", "bind_ip": "127.0.0.1", "port": 5021},
        "mqtt": {"enabled": True, "host": "broker", "base_topic": "plant"},
        "modbus_poll": {"points": [{"name": "x", "unit": 1, "fn": 3, "address": 0}]}})
    broken.modbus_poll.points = [None]
    assert C.mqtt_warnings(broken, []) == []
    assert C.mqtt_clashes(m, [m, broken]) == []  # (itself and the broken one: skipped)
    assert C.mqtt_start_warnings([broken, m])[0] == []
    other = MappingConfig.from_dict({**m.to_dict(), "id": "otherid0001", "name": "gw3"})
    assert C.mqtt_clashes(m, [broken, other]), "the clash with gw3 was lost next to gw2"
    print("MQTT topics: a doubled point topic named; a broken model compared with nothing  OK")


def test_section_rules():
    refused(LdapSettings.from_dict({"enabled": True, "server_uri": "ldap://h",
                                    "user_dn_template": "uid={username}",
                                    "default_role": "root"}).validate,
            "LDAP default role must be one of admin, operator, viewer or blank")
    refused(OidcSettings.from_dict({"enabled": True, "issuer": "https://idp",
                                    "client_id": "c", "client_secret": "s",
                                    "default_role": "god"}).validate,
            "OIDC default role must be one of")
    for entry, needle in (("ftp://host:1", "Cluster peer scheme must be http or https"),
                          ("host:abc", "Cluster peer port is not a number"),
                          ("host:0", "Cluster peer port must be 1..65535"),
                          ("https://host:70000", "Cluster peer port must be 1..65535")):
        refused(lambda e=entry: C.parse_cluster_peer(e), needle)
    assert C.parse_cluster_peer("HTTPS://node.lan:8443") == ("https", "node.lan", 8443)
    c = ClusterSettings(enabled=True, key="k", discovery_port="lots")  # built in code
    refused(c.validate, "Cluster discovery port must be a number")
    c = ClusterSettings.from_dict({"enabled": True, "key": "k", "advertise_ip": "10.0.0.256"})
    refused(c.validate, "Cluster advertise IP is not a valid address: 10.0.0.256")
    c = ClusterSettings.from_dict({"enabled": True, "key": "k", "peers": ["gopher://x:1"]})
    refused(c.validate, "Cluster peer scheme must be http or https")
    n = {"enabled": True, "webhook_url": "https://hooks.example/x"}
    refused(NotificationSettings.from_dict({**n, "webhook_format": "irc"}).validate,
            "Webhook format must be one of json, slack")
    mail = {"enabled": True, "email_to": "ops@example.com", "smtp_host": "mx"}
    refused(NotificationSettings.from_dict({**mail, "smtp_port": 0}).validate,
            "SMTP port must be between 1 and 65535")
    refused(NotificationSettings.from_dict({**mail, "smtp_security": "tls1"}).validate,
            "SMTP security must be one of starttls, ssl, none")
    refused(NotificationSettings.from_dict({**mail, "repeat_s": 86401}).validate,
            "The repeat interval must be between 0 and 86400 seconds")
    NotificationSettings.from_dict({**mail, "repeat_s": 86400}).validate()
    print("LDAP/OIDC roles, cluster peers / discovery / advertise IP, webhook and SMTP  OK")


def test_update_rules():
    assert C.update_url_problem("") == "An update URL is needed."
    assert C.update_url_problem(None) == "An update URL is needed."
    assert "is not an http:// or https:// address" in C.update_url_problem("http://[::1")
    assert "user name or password" in C.update_url_problem("https://u:p@h/x")
    assert C.update_url_problem("https://mirror.example/ser2netweb") is None
    src = UpdateSource(kind="ftp")
    assert src.problem() == '"ftp" is not an update source: use github, folder, url or peer.'
    assert UpdateSource(kind="peer", node="").problem().startswith("A cluster node")
    assert UpdateSource(kind="url", url="https://h/x").label() == "url https://h/x"
    u = UpdateSettings()
    u.require_github_match = "yes"
    refused(u.validate, "updates.require_github_match: use true or false")
    u = UpdateSettings()
    u.allow_peer_install = 1
    refused(u.validate, "updates.allow_peer_install: use true or false")
    print("updates: URL problems, a source kind that is none, the two switches  OK")


def test_fleet_rules():
    assert C.fleet_url("HTTPS://Node.LAN:8443/ui/") == "https://node.lan:8443/ui"
    assert C.fleet_url("https://Node.LAN:abc") == "https://node.lan:abc"
    assert C.fleet_url("https://[FD00::1]/") == "https://[fd00::1]"
    assert "user name or password" in C.fleet_url_problem("https://u@node:1")
    assert C.tls_fingerprint(5) == "" and C.tls_fingerprint(":".join(["AB"] * 32)) == SHA
    good = dict(id=NODE_ID, name="n1", url="https://n1:8443", token="tok")
    assert FleetNode(**good).problem() is None
    for over, needle in (({"id": "xyz"}, "A remote node needs an ID of 16 hex digits"),
                         ({"name": "a\x07b"}, "A node's name is 1 to 64 characters"),
                         ({"name": 5}, "A node's name is 1 to 64 characters"),
                         ({"tls_sha256": "ABCD"}, "The certificate fingerprint of n1 is not"),
                         ({"plain_http_trusted": "yes"}, "fleet.nodes.plain_http_trusted: use"),
                         ({"may_install": 1}, "fleet.nodes.may_install: use true or false")):
        problem = FleetNode(**{**good, **over}).problem()
        assert problem and needle in problem, (over, problem)
    said = []
    assert FleetSettings.from_dict({"nodes": "n1"}, said).nodes == []
    assert said and "has no list of nodes" in said[0], said
    said = []
    f = FleetSettings.from_dict({"nodes": [{"id": NODE_ID, "url": "https://n9.lan:8443",
                                            "token": "t"}]}, said)
    assert [n.name for n in f.nodes] == ["n9.lan:8443"], (f.nodes, said)
    # more than FLEET_NODES_MAX: the rest are left out, once
    many = [{"url": f"https://n{i}.lan", "token": "t", "name": f"n{i}"}
            for i in range(C.FLEET_NODES_MAX + 3)]
    said = []
    f = FleetSettings.from_dict({"nodes": many}, said)
    assert len(f.nodes) == C.FLEET_NODES_MAX, len(f.nodes)
    assert said == [f"fleet: more than {C.FLEET_NODES_MAX} remote nodes: the rest were left "
                    "out"], said
    f.nodes.append(FleetNode(**{**good, "id": "fedcba9876543210"}))
    refused(f.validate, f"At most {C.FLEET_NODES_MAX} remote nodes")
    f = FleetSettings(nodes=[FleetNode(**good), FleetNode(**{**good, "name": "n2"})])
    refused(f.validate, f"Two remote nodes have the ID {NODE_ID}")
    f.nodes[0].name = "\x00"
    refused(f.validate, "A node's name is 1 to 64 characters")
    print("fleet: addresses, node problems, a section that is no list, the node limit, "
          "doubled IDs  OK")


def dest(**over):
    d = ArchiveDestination(id=NODE_ID, name="d", protocol="sftp", host="files.lan",
                           credentials={"password": "pw"})
    for k, v in over.items():
        setattr(d, k, v)
    return d


def test_archive_destination_problems():
    assert dest().problem() is None
    cases = (
        ({"id": "nope"}, "An archive destination needs an ID of 16 hex digits"),
        ({"name": ""}, "name is 1 to 64 characters"),
        ({"protocol": "gopher"}, "gopher is not a kind of archive destination"),
        ({"host": "h\x01"}, "host: text of at most 500 characters"),
        ({"username": 7}, "username: text of at most 500 characters"),
        ({"gzip": "yes"}, "gzip: use true or false"),
        ({"port": 70000}, "The port is a number from 1 to 65535"),
        ({"port": True}, "The port is a number from 1 to 65535"),
        ({"credentials": {"token": "x"}}, "The credentials are a password, a private key"),
        ({"credentials": "pw"}, "The credentials are a password"),
        ({"host": " "}, "host name or IP address is missing"),
        ({"host": "a/b"}, "host name or IP address is missing"),
        ({"protocol": "webdav", "url": "ftp://dav.lan/x"}, "The address is an https:// URL"),
        ({"protocol": "webdav", "url": "https://u:p@dav.lan/x"}, "The address is an https://"),
        ({"protocol": "s3", "url": "https://s3.lan", "bucket": "logs", "region": "EU_1"},
         "The region is a name such as eu-central-1"),
        ({"protocol": "s3", "url": "https://s3.lan", "bucket": "logs",
          "s3_addressing": "dns"}, "S3 addressing is path or virtual"),
        ({"protocol": "s3", "url": "https://s3.lan", "bucket": "logs", "username": "AK"},
         "S3 needs an access key and its secret key"),
        ({"host_key": "ssh-dss AAAA"}, "The SSH host key is not one"),
        ({"format": "xml"}, "xml is not a format for serial and network lines"),
        ({"can_format": "mf4"}, "mf4 is not a format for CAN buses"),
        ({"schedule": "weekly"}, "The schedule is hourly, daily or when a segment closes"),
        ({"lines": ["m-ok1", "x-1"]}, "The lines are all, or a list of line keys"),
        ({"lines": "all"}, "The lines are all, or a list of line keys"),
    )
    for over, needle in cases:
        problem = dest(**over).problem()
        assert problem and needle in problem, (over, problem)
    s3 = dest(protocol="s3", url="https://s3.lan", bucket="logs", username="AK",
              credentials={"secret_key": "SK"}, region="eu-central-1")
    assert s3.problem() is None, s3.problem()
    print(f"archive destinations: {len(cases)} problems, each with its message  OK")


def test_archive_settings_from_dict():
    said = []
    assert ArchiveSettings.from_dict(["x"], said).empty()
    assert said and "is not an object: no archive destination is used" in said[0], said
    said = []
    out = ArchiveSettings.from_dict({"destinations": {"a": 1}}, said)
    assert out.destinations == [] and "is not a list: no archive destination" in said[0], said
    # more than ARCHIVE_DESTINATIONS_MAX
    items = [{"name": f"d{i}", "protocol": "sftp", "host": "h.lan",
              "credentials": {"password": "pw"}} for i in range(C.ARCHIVE_DESTINATIONS_MAX + 2)]
    said = []
    out = ArchiveSettings.from_dict({"destinations": items}, said)
    assert len(out.destinations) == C.ARCHIVE_DESTINATIONS_MAX
    assert said == [f"history.archive: more than {C.ARCHIVE_DESTINATIONS_MAX} destinations: "
                    "the rest were left out"], said
    said = []
    h = HistorySettings.from_dict({"lines": ["m-a"]}, said)
    assert h.lines == {} and "history.lines [\"m-a\"] is not an object" in said[0], said
    print("archive / history sections: no object, no list, the destination limit, lines  OK")


def test_users_and_tokens_on_load():
    cfg = AppConfig.from_dict({"users": [
        {"username": "a", "password_hash": "x", "role": "root", "source": "kerberos"}]})
    u = cfg.users[0]
    assert (u.role, u.source) == ("viewer", "local"), (u.role, u.source)
    cfg = AppConfig.from_dict({"scoped_api_tokens": {"a": 1}, "personal_tokens": "t",
                               "api_tokens": 5, "pools": "p"})
    notes = "\n".join(cfg.load_notes)
    for needle in ("scoped_api_tokens is not a list", "personal_tokens is not a list",
                   "api_tokens is not a list", "pools is not a list"):
        assert needle in notes, (needle, notes)
    assert not (cfg.scoped_api_tokens or cfg.personal_tokens or cfg.api_tokens or cfg.pools)
    tok = {"sha256": SHA, "user": "a", "name": "t", "role": "viewer", "id": NODE_ID}
    many = [{**tok, "name": f"t{i}", "sha256": f"{i:064x}"} for i in range(C.PERSONAL_TOKENS_MAX + 1)]
    cfg = AppConfig.from_dict({"users": [{"username": "a", "password_hash": "x"}],
                               "personal_tokens": ["junk", *many]})
    notes = "\n".join(cfg.load_notes)
    assert "personal_tokens entry #1 is not an object" in notes, notes
    assert f"more than {C.PERSONAL_TOKENS_MAX} personal tokens" in notes, notes
    assert len(cfg.personal_tokens) == C.PERSONAL_TOKENS_MAX
    ids = [t.id for t in cfg.personal_tokens]
    assert ids[0] == NODE_ID and len(set(ids)) == len(ids), "a doubled id was kept"
    print("load: an unknown role / source, token lists that are no lists, the personal token "
          "limit and doubled ids  OK")


def test_pools_on_load_and_save():
    cfg = AppConfig.from_dict({"pools": [{"name": "p1", "port": 5000, "rotate": "yes"}]})
    assert cfg.pools == [] and "enabled and rotate must be true or false" in \
        "\n".join(cfg.load_notes), cfg.load_notes
    items = [{"name": f"p{i}", "port": 6000 + i} for i in range(C.POOLS_MAX + 1)]
    cfg = AppConfig.from_dict({"pools": items})
    assert len(cfg.pools) == C.POOLS_MAX
    assert f"at most {C.POOLS_MAX} pools are kept" in "\n".join(cfg.load_notes)
    pools = [C.PortPool(name=f"q{i}", port=7000 + i) for i in range(C.POOLS_MAX + 1)]
    assert cfg.pools_problem(pools) == f"At most {C.POOLS_MAX} port pools can be set."
    print("pools: a switch that is no boolean, the pool limit on load and in an edit  OK")


def test_admin_and_token_rules():
    cfg = AppConfig()
    cfg.admin_ui.language = "fr"
    refused(cfg.validate, "The default language must be one of auto")
    cfg = AppConfig()
    cfg.scoped_api_tokens = [C.ScopedToken(name="mon", sha256=SHA, scopes=("nonsense",))]
    refused(cfg.validate, "The API token mon has no scope of")
    cfg = AppConfig()
    cfg.api_tokens = [C.ApiToken(name="Mon", sha256=SHA)]
    cfg.scoped_api_tokens = [C.ScopedToken(name="mon", sha256=SHA, scopes=("fleet-monitor",))]
    refused(cfg.validate, "There is a token named 'mon' already")
    assert C.node_name_problem(5) == "The instance name must be text."
    print("admin UI language, scoped tokens without a scope / with a taken name  OK")


def test_problems_survive_broken_models():
    """problems() / validate_for_save() on a config whose mappings can't even be compared:
    a line / a ConfigError that says so, never another exception."""
    def broken_config():
        cfg = AppConfig.from_dict({"mappings": [
            {"name": "a", "serial": {"port": "/dev/ttyS1"}, "network": {"port": 4001}}]})
        return cfg, cfg.mappings[0]
    cfg, m = broken_config()
    m.serial = None  # a model broken in code
    lines = cfg.problems()
    assert any(line.startswith("mappings: ") for line in lines), lines
    assert any(line.startswith("mapping 'a': ") for line in lines), lines
    # start-up accepts what was broken; a save that leaves it so is accepted
    cfg.tolerate_problems()
    still = cfg.validate_for_save()
    assert "clashes" in still and f"mapping {m.id}" in still, still
    # a part that changed since start-up accepted it: refused, as a ConfigError
    cfg, m = broken_config()
    m.serial = None
    cfg.tolerated = {f"mapping {m.id}": "what it held at start-up"}
    refused(cfg.validate_for_save, "'NoneType' object has no attribute")
    # the part unchanged, but the clashes (not accepted at start-up) can't be compared
    cfg.tolerated = {f"mapping {m.id}": C._mapping_content(m)}
    refused(cfg.validate_for_save, "'NoneType' object has no attribute")
    # a part broken in code that raises something else: a ConfigError with its text
    cfg3 = AppConfig()
    cfg3.tolerated = {"other": None}
    cfg3.cluster = ClusterSettings(enabled=True, key="k", discovery_port=[1])
    refused(cfg3.validate_for_save, "Cluster discovery port must be a number")
    print("problems() / validate_for_save(): broken models become a line / a ConfigError  OK")


# ---------------------------------------------------------------------------
# seeded fuzz
# ---------------------------------------------------------------------------
_SCALARS = (None, True, False, 0, 1, -1, 65536, 2 ** 70, 0.5, -0.0, float("inf"),
            float("nan"), "", " ", "0", "1", "true", "false", "abc", "\x00", "\ud800",
            "10.0.0.1", "::", "/dev/ttyS0", "COM3", "plant/#", "a" * 300)


def _rand_value(rng: random.Random, depth: int = 0):
    r = rng.random()
    if depth < 2 and r < 0.15:
        return [_rand_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    if depth < 2 and r < 0.25:
        return {rng.choice(("a", "name", "port", "x")): _rand_value(rng, depth + 1)
                for _ in range(rng.randint(0, 3))}
    return rng.choice(_SCALARS)


_MAPPING_KEYS = {
    "": ("name", "kind", "enabled", "id"),
    "serial": ("port", "baudrate", "bytesize", "parity", "stopbits", "flowcontrol",
               "rts_on_open", "match", "advanced"),
    "network": ("mode", "protocol", "bind_ip", "port", "remote_host", "remote_port",
                "max_connections", "tls", "tls_cert", "tls_key", "allowed_client_ips",
                "udp_targets", "udp_peer_host", "udp_peer_port", "writer_client_ips",
                "remote_targets", "pool", "port_linger_s", "client_queue_max"),
    "options": ("banner", "idle_timeout_s", "poll_string", "pack_delimiter", "pack_gap_ms",
                "content_rules", "modbus_unit_map", "trace_format"),
    "mqtt": ("enabled", "host", "port", "qos", "base_topic", "payload_format",
             "sparkplug_group_id"),
    "modbus_poll": ("interval_s", "points", "block_reads"),
}


def _rand_mapping(rng: random.Random) -> dict:
    d = {"name": "fz", "serial": {"port": "/dev/ttyS0"},
         "network": {"bind_ip": "127.0.0.1", "port": 4001}}
    for _ in range(rng.randint(1, 6)):
        section = rng.choice(list(_MAPPING_KEYS))
        key = rng.choice(_MAPPING_KEYS[section])
        value = _rand_value(rng)
        if section == "":
            d[key] = value
        elif rng.random() < 0.05:
            d[section] = value  # the whole section of a wrong shape
        else:
            if not isinstance(d.get(section), dict):
                d[section] = {}
            d[section][key] = value
    if rng.random() < 0.3:
        d.setdefault("modbus_poll", {})
        if isinstance(d["modbus_poll"], dict):
            d["modbus_poll"]["points"] = [
                {k: _rand_value(rng) if rng.random() < 0.3 else v
                 for k, v in {"name": "p", "unit": 1, "fn": 3, "address": 0,
                              "dtype": "uint16", "scale": 1}.items()}]
    return d


def test_fuzz_mapping_readers():
    seed = int(os.environ.get("FUZZ_SEED", "20261218"))
    rng = random.Random(seed)
    outcomes = {"read+ok": 0, "read+refused": 0, "not read": 0}
    for i in range(1500):
        d = _rand_mapping(rng)
        try:
            try:
                m = MappingConfig.from_dict(d)
            except ConfigError as e:
                assert str(e).strip(), "a refusal without a message"
                outcomes["not read"] += 1
                continue
            for check in (m.validate, m.validate_input):
                try:
                    check()
                except ConfigError as e:
                    assert str(e).strip(), "a refusal without a message"
                    outcomes["read+refused"] += 1
                    break
            else:
                outcomes["read+ok"] += 1
                # what was accepted round-trips through JSON as itself (compared as JSON
                # text: a NaN a section kept is not equal to itself)
                text = json.dumps(m.to_dict(), sort_keys=True)
                again = MappingConfig.from_dict(json.loads(text))
                assert json.dumps(again.to_dict(), sort_keys=True) == text, \
                    "an accepted mapping changed on reload"
            m.ignored_settings()
            C.mqtt_warnings(m, [m])
        except Exception:
            print(f"FUZZ FAILURE: seed={seed} iteration={i} input={d!r}")
            raise
    assert outcomes["read+refused"] > 100 and outcomes["read+ok"] > 50, outcomes
    print(f"fuzz (seed {seed}): 1500 random mappings -> {outcomes}; only ConfigError  OK")


_TOP_KEYS = ("admin_ui", "users", "api_tokens", "personal_tokens", "scoped_api_tokens",
             "pools", "fleet", "history", "updates", "cluster", "notifications", "syslog",
             "ldap", "oidc", "session_timeout_s", "external_users_expire_days",
             "trace_max_age_days", "log_max_age_days", "mappings")


def test_fuzz_app_config_load():
    seed = int(os.environ.get("FUZZ_SEED", "20261218")) + 1
    rng = random.Random(seed)
    loaded = refused_n = 0
    for i in range(600):
        d = {}
        for _ in range(rng.randint(1, 4)):
            key = rng.choice(_TOP_KEYS)
            d[key] = (_rand_value(rng) if rng.random() < 0.6 else
                      {rng.choice(("enabled", "port", "nodes", "lines", "key", "bind_ip",
                                   "default_mb", "destinations", "mode", "sources")):
                       _rand_value(rng)})
        try:
            try:
                cfg = AppConfig.from_dict(d)
            except ConfigError as e:
                assert str(e).strip()
                refused_n += 1
                continue
            loaded += 1
            cfg.problems()
            assert all(isinstance(n, str) for n in cfg.load_notes)
        except Exception:
            print(f"FUZZ FAILURE: seed={seed} iteration={i} input={d!r}")
            raise
    assert loaded > 200, (loaded, refused_n)
    print(f"fuzz (seed {seed}): 600 random config.json -> {loaded} loaded, {refused_n} refused "
          "with a message  OK")


def main():
    test_serial_rules()
    test_network_rules()
    test_udp_helpers()
    test_udp_edit_rules()
    test_sharing_edit_rules()
    test_mqtt_rules()
    test_modbus_poll_rules()
    test_mapping_rules()
    test_mqtt_topic_clash_messages()
    test_section_rules()
    test_update_rules()
    test_fleet_rules()
    test_archive_destination_problems()
    test_archive_settings_from_dict()
    test_users_and_tokens_on_load()
    test_pools_on_load_and_save()
    test_admin_and_token_rules()
    test_problems_survive_broken_models()
    test_fuzz_mapping_readers()
    test_fuzz_app_config_load()
    print("\nPASS: configuration rules and their messages; fuzzed readers")


if __name__ == "__main__":
    main()
