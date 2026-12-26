**🌐 [Türkçe](MONITORING.md) · [English](../MONITORING.md)**

# Prometheus, Grafana ve Syslog ile izleme ve merkezi loglama

ser2netweb kutudan çıktığı gibi Prometheus metrikleri sunar ve denetim kayıtlarını,
işletim/içerik uyarılarını ve servis log'larını, hiçbir harici bağımlılık olmadan, herhangi bir
RFC 5424 Syslog toplayıcısına ya da SIEM'e akıtabilir.

Kullanıma hazır dosyalar [`packaging/monitoring/`](../../packaging/monitoring/) altındadır:

| Dosya | Amaç |
|---|---|
| [`prometheus-scrape.yml`](../../packaging/monitoring/prometheus-scrape.yml) | `/api/v1/metrics` için kopyalayıp yapıştırılacak bir Prometheus tarama (scrape) işi |
| [`prometheus-alerts.yml`](../../packaging/monitoring/prometheus-alerts.yml) | süreç, seri, Modbus, MQTT, CAN, geçmiş, arşiv ve Syslog sağlığı için yüklemeye hazır 16 uyarı kuralı |
| [`grafana-dashboard.json`](../../packaging/monitoring/grafana-dashboard.json) | `$datasource` ve `$instance` seçicileriyle içe aktarılabilir Grafana 10/11/12 panosu |

---

## 1. Prometheus taraması (scraping)

ser2netweb Prometheus metin formatını (`text/plain; version=0.0.4`) iki yolda sunar:

- **`GET /api/v1/metrics`** — bir REST API Bearer token'ıyla kimlik doğrulanır (Prometheus için önerilir).
  Scraper'ın eşlemeleri değiştirememesi ve gizli bilgileri okuyamaması için **Ayarlar → REST API
  token'ı → Diğer token'lar** altında ona ayrılmış, salt okunur bir **`viewer`** token'ı oluşturun.
- **`GET /metrics`** — bir web arayüzü oturum cookie'siyle kimlik doğrulanır (tarayıcı olmayan istemciler `401` alır).

Başarılı `/api/v1/metrics` ve `/metrics` taramaları `all.log`'a yazılmaz; böylece sık tarama
log'larınızı hiçbir zaman doldurmaz.

viewer token'ını `/etc/prometheus/ser2netweb.token` dosyasına kaydedin (`chmod 600`) ve
[`packaging/monitoring/prometheus-scrape.yml`](../../packaging/monitoring/prometheus-scrape.yml)'deki işi ekleyin:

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

## 2. Grafana panosu

[`packaging/monitoring/grafana-dashboard.json`](../../packaging/monitoring/grafana-dashboard.json)
dosyasını Grafana'da içe aktarın (**Dashboards → New → Import → Upload dashboard JSON file**),
Prometheus veri kaynağınızı seçin ve **Instance** açılır listesinden bir ya da daha çok kurulum seçin.

Pano yalnızca Grafana'nın yerleşik panellerini kullanır (üçüncü taraf eklenti yok) ve beş satıra ayrılmıştır:

1. **Overview & Process Health** — kurulumun erişilebilirliği, çalışan ve yapılandırılmış eşlemeler, etkin istemciler,
   CAN hatları, çalışma süresi, veri diski kullanımı, olay döngüsü gecikmesi/takılmaları, saat sıçramaları, açık dosya
   tanımlayıcıları ve TLS sertifikasının kalan günleri.
2. **Serial Bridges & Clients** — eşleme başına RX/TX verimi, bağlı istemciler, veri yok alarmları,
   seri yeniden bağlanmalar, cihaz kayıpları, açma/bağlanma hataları, atılan baytlar/istemciler ve dışarı bağlantı durumu.
3. **Modbus & MQTT Gateways** — okunan Modbus unit'lerinin erişilebilirliği ve hata oranları,
   unit başına iyi yanıt almayan istekler ve yanıt zamanları, hattın doluluğu, MQTT broker bağlantı
   durumu ve atılan MQTT mesajları.
4. **CAN Buses** — RX/TX çerçeve hızları, hat yükü %, etkin oturumlar, hatalı/atılan çerçeveler, adaptörün TEC/REC
   hata sayaçları ve bozulmuş bağlantı durumları (`bus-off`, `error-passive`, `error-warning`).
5. **Traffic History, Archive Sync & Syslog** — diskte kapladığı yer, kayıt/duraklatılmış durumu, özet zinciri (hash-chain)
   bütünlüğü, boşluk sayaçları, arşiv hedefi sağlığı/birikmesi ve RFC 5424 Syslog teslim hızları/hataları.

---

## 3. Prometheus uyarı kuralları

[`packaging/monitoring/prometheus-alerts.yml`](../../packaging/monitoring/prometheus-alerts.yml) dosyasını
Prometheus kural dizininize kopyalayın ve `rule_files:` altında ona başvurun. İçerdiği kurallar şunlarda uyarır:

- **Kurulum ve çalışma zamanı:** `Ser2netwebDown`, `Ser2netwebEventLoopStall`, `Ser2netwebDiskSpaceLow`,
  `Ser2netwebFdUsageHigh`, `Ser2netwebTlsCertExpiringSoon` (< 14 gün).
- **Seri, Modbus ve MQTT:** `Ser2netwebMappingNotRunning`, `Ser2netwebMappingNoData`,
  `Ser2netwebModbusUnitOffline`, `Ser2netwebMqttDisconnected`.
- **CAN hatları:** `Ser2netwebCanBusOff`.
- **Geçmiş, arşiv ve Syslog:** `Ser2netwebHistoryPaused`, `Ser2netwebHistoryChainBroken`,
  `Ser2netwebArchiveFailing`, `Ser2netwebArchiveBehind`, `Ser2netwebSyslogDown`,
  `Ser2netwebSyslogDropping`.

---

## 4. Merkezi Syslog (RFC 5424) akışı

ser2netweb 3.7.0'dan itibaren olayları **Ayarlar → Syslog (RFC 5424)** altından (varsayılan olarak kapalı)
doğrudan merkezi bir Syslog toplayıcısına ya da SIEM'e (rsyslog, syslog-ng, Graylog, Splunk, Vector/Loki) iletebilirsiniz.

### Taşıma ve çerçeveleme

| Taşıma | Alışılmış port | Notlar |
|---|---|---|
| `udp` | `514` | RFC 5426 datagram'ları; düşük ek yük, garantisiz (best-effort), şifresiz |
| `tcp` | `514` | RFC 6587 `octet-counting` (varsayılan) ya da `newline` çerçeveleme; artan beklemeyle yeniden bağlanan kalıcı bağlantı |
| `tls` | `6514` | `octet-counting` (varsayılan) ya da `newline` ile RFC 5425 TLS 1.2+; sertifika ve host adı varsayılan olarak doğrulanır, isteğe bağlı özel CA dosyası (PEM ya da DER) |

Port taşımadan ayrı ayarlanır: ser2netweb'in kendi varsayılanı her taşımada `514`'tür; TLS
seçince `6514`'ü (ya da toplayıcınızın portunu) girin.

Teslim, sınırlı bir arka plan kuyruğunda (1.024 mesaj) çalışır; böylece ulaşılamayan bir toplayıcı
seri köprüleri, CAN hatlarını ya da web arayüzünü hiçbir zaman durdurmaz. Syslog etkinken `/api/v1/metrics`
kendiliğinden `ser2net_syslog_up`, `ser2net_syslog_sent_total`, `ser2net_syslog_failed_total` ve
`ser2net_syslog_dropped_total` metriklerini sunar.

### Akışlar ve yapılandırılmış veri

Her mesaj RFC 5424'e uyar (`VERSION=1`, UTC, mikrosaniyeli zaman damgası) ve `[ser2netweb@32473 ...]`
yapılandırılmış veri öğesini taşır:

- **`audit`** (`MSGID=audit`): her denetim kaydı (`stream="audit"`, `action="..."`, `ip="..."`, `user="..."`, `instance="..."`).
- **`alerts`** (`MSGID=alert`): işletim ve içerik izleme uyarıları (`stream="alerts"`, `event="..."`, `mapping="..."`, `rule="..."`, `direction="..."`, `instance="..."`). Uyarılar, webhook/e-posta bildirimleri kapalı olsa bile Syslog'a gider.
- **`system`** (`MSGID=system`): servisin `all.log` satırları (`stream="system"`, `instance="..."`).

IP adreslerini ağlarına kadar maskelemek (`10.0.5.x` / IPv6 `/48`) ve hesap adlarını ve trafik
alıntılarını göndermemek için **Syslog iletilerinde kişisel verileri gönderme**'yi işaretleyin — bkz. [Kişisel veriler](PRIVACY.md).

### Toplayıcı örnekleri

**rsyslog (6514 portunda TLS, RFC 5425 octet-counting):**

```text
module(load="imtcp" StreamDriver.Name="gtls" StreamDriver.Mode="1" StreamDriver.AuthMode="anon")
input(type="imtcp" port="6514")
if $app-name == 'ser2netweb' then /var/log/ser2netweb-remote.log
& stop
```

**Vector (TCP/TLS syslog kaynağı -> Loki / Elasticsearch / dosya):**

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

## 5. `config.json`'da yapılandırma ve yeniden başlatmadan yükleme

Syslog ayarlarını doğrudan `config.json`'da da yönetebilir ve `ser2netweb --reload` ya da
`systemctl reload ser2netweb` ile yeniden başlatmadan uygulayabilirsiniz:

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
