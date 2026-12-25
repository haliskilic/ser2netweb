**🌐 [Türkçe](tr/MONITORING.md) · [English](MONITORING.md)**

# Monitoring & Centralized Logging (Prometheus, Grafana & Syslog)

ser2netweb exposes Prometheus metrics out of the box and can stream audit records,
operational/content alerts, and service logs to any RFC 5424 Syslog collector or SIEM
with zero external dependencies.

Ready-to-use files live under [`packaging/monitoring/`](../packaging/monitoring/):

| File | Purpose |
|---|---|
| [`prometheus-scrape.yml`](../packaging/monitoring/prometheus-scrape.yml) | Copy-paste Prometheus scrape job for `/api/v1/metrics` |
| [`prometheus-alerts.yml`](../packaging/monitoring/prometheus-alerts.yml) | 16 ready-to-load alerting rules for process, serial, Modbus, MQTT, CAN, history, archive, and Syslog health |
| [`grafana-dashboard.json`](../packaging/monitoring/grafana-dashboard.json) | Importable Grafana 10/11/12 dashboard with `$datasource` and `$instance` selectors |

---

## 1. Prometheus Scraping

ser2netweb serves Prometheus text exposition format (`text/plain; version=0.0.4`) on two paths:

- **`GET /api/v1/metrics`** — authenticated with a REST API Bearer token (recommended for Prometheus).
  Create a dedicated read-only **`viewer`** token under **Settings → REST API token → More tokens** so the
  scraper cannot modify mappings or read secrets.
- **`GET /metrics`** — authenticated with a web UI session cookie (non-browser clients receive `401`).

Successful `/api/v1/metrics` and `/metrics` scrapes are not logged to `all.log` so high-frequency
scraping never fills your logs.

Save the viewer token in `/etc/prometheus/ser2netweb.token` (`chmod 600`) and add the job from
[`packaging/monitoring/prometheus-scrape.yml`](../packaging/monitoring/prometheus-scrape.yml):

```yaml
scrape_configs:
  - job_name: ser2netweb
    scrape_interval: 15s
    metrics_path: /api/v1/metrics
    scheme: https
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/ser2netweb.token
    static_configs:
      - targets: ["gateway-01.example.local:8080"]
```

---

## 2. Grafana Dashboard

Import [`packaging/monitoring/grafana-dashboard.json`](../packaging/monitoring/grafana-dashboard.json)
in Grafana (**Dashboards → New → Import → Upload dashboard JSON file**), pick your Prometheus
data source, and select one or more instances from the **Instance** dropdown.

The dashboard uses built-in Grafana panels only (no third-party plugins) and is organized into five rows:

1. **Overview & Process Health** — instance availability, running vs. configured mappings, active clients,
   CAN buses, uptime, data disk usage, event-loop lag/stalls, clock steps, open file descriptors, and
   TLS certificate days remaining.
2. **Serial Bridges & Clients** — RX/TX throughput per mapping, connected clients, no-data alarms,
   serial reconnects, device losses, open/connect failures, dropped bytes/clients, and outbound link state.
3. **Modbus & MQTT Gateways** — polled Modbus unit reachability and error rates, requests
   without a good reply and response times per unit, how busy the line is, MQTT broker connection
   state, and dropped MQTT messages.
4. **CAN Buses** — RX/TX frame rates, bus load %, active sessions, error/dropped frames, adapter TEC/REC
   error counters, and degraded link states (`bus-off`, `error-passive`, `error-warning`).
5. **Traffic History, Archive Sync & Syslog** — disk footprint, recording/paused state, hash-chain
   integrity, gap counters, archive destination health/backlog, and RFC 5424 Syslog delivery rates/errors.

---

## 3. Prometheus Alerting Rules

Copy [`packaging/monitoring/prometheus-alerts.yml`](../packaging/monitoring/prometheus-alerts.yml) to
your Prometheus rules directory and reference it under `rule_files:`. Included rules alert on:

- **Instance & Runtime:** `Ser2netwebDown`, `Ser2netwebEventLoopStall`, `Ser2netwebDiskSpaceLow`,
  `Ser2netwebFdUsageHigh`, `Ser2netwebTlsCertExpiringSoon` (< 14 days).
- **Serial, Modbus & MQTT:** `Ser2netwebMappingNotRunning`, `Ser2netwebMappingNoData`,
  `Ser2netwebModbusUnitOffline`, `Ser2netwebMqttDisconnected`.
- **CAN Buses:** `Ser2netwebCanBusOff`.
- **History, Archive & Syslog:** `Ser2netwebHistoryPaused`, `Ser2netwebHistoryChainBroken`,
  `Ser2netwebArchiveFailing`, `Ser2netwebArchiveBehind`, `Ser2netwebSyslogDown`,
  `Ser2netwebSyslogDropping`.

---

## 4. Centralized Syslog (RFC 5424) Streaming

Starting with ser2netweb 3.7.0, you can forward events directly to a central Syslog collector or SIEM
(rsyslog, syslog-ng, Graylog, Splunk, Vector/Loki) under **Settings → Syslog (RFC 5424)** (off by default).

### Transports & Framing

| Transport | Usual port | Notes |
|---|---|---|
| `udp` | `514` | RFC 5426 datagrams; low overhead, best-effort, unencrypted |
| `tcp` | `514` | RFC 6587 `octet-counting` (default) or `newline` framing; persistent connection with backoff reconnect |
| `tls` | `6514` | RFC 5425 TLS 1.2+ with `octet-counting` (default) or `newline`; certificate & hostname verified by default, optional custom CA file (PEM or DER) |

The port is set apart from the transport: ser2netweb's own default is `514` for every
transport, so enter `6514` (or your collector's port) when you pick TLS.

Delivery runs in a bounded background queue (1,024 messages) so an unreachable collector never stalls
serial bridges, CAN buses, or the web UI. When Syslog is enabled, `/api/v1/metrics` automatically
exposes `ser2net_syslog_up`, `ser2net_syslog_sent_total`, `ser2net_syslog_failed_total`, and
`ser2net_syslog_dropped_total`.

### Streams & Structured Data

Every message follows RFC 5424 (`VERSION=1`, UTC microsecond timestamp) with structured data element
`[ser2netweb@32473 ...]`:

- **`audit`** (`MSGID=audit`): every audit record (`stream="audit"`, `action="..."`, `ip="..."`, `user="..."`, `instance="..."`).
- **`alerts`** (`MSGID=alert`): operational & content-watch alerts (`stream="alerts"`, `event="..."`, `mapping="..."`, `rule="..."`, `direction="..."`, `instance="..."`). Alerts stream to Syslog even if webhook/e-mail notifications are turned off.
- **`system`** (`MSGID=system`): service `all.log` lines (`stream="system"`, `instance="..."`).

Tick **Leave out personal data in Syslog messages** to mask IP addresses to their network (`10.0.5.x` / IPv6 `/48`)
and omit account names and traffic excerpts — see [Personal data](PRIVACY.md).

### Collector Snippets

**rsyslog (TLS on port 6514, RFC 5425 octet-counting):**

```text
module(load="imtcp" StreamDriver.Name="gtls" StreamDriver.Mode="1" StreamDriver.AuthMode="anon")
input(type="imtcp" port="6514")
if $app-name == 'ser2netweb' then /var/log/ser2netweb-remote.log
& stop
```

**Vector (TCP/TLS syslog source -> Loki / Elasticsearch / file):**

```toml
[sources.ser2netweb_syslog]
type = "syslog"
address = "0.0.0.0:6514"
mode = "tcp"

[sources.ser2netweb_syslog.tls]
enabled = true
crt_file = "/etc/vector/syslog.crt"
key_file = "/etc/vector/syslog.key"
```

---

## 5. Configuration in `config.json` & Live Reload

You can also manage Syslog settings directly in `config.json` and apply them without restarting
via `ser2netweb --reload` or `systemctl reload ser2netweb`:

```json
"syslog": {
  "enabled": true,
  "host": "siem.example.local",
  "port": 6514,
  "transport": "tls",
  "framing": "octet-counting",
  "facility": "local0",
  "streams": ["audit", "alerts"],
  "app_name": "ser2netweb",
  "ca_file": "/etc/ssl/certs/siem-ca.pem",
  "tls_verify": true,
  "mask_personal_data": false
}
```
