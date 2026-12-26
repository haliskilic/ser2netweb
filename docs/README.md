# ser2netweb Documentation / Belgeler

Online documentation: https://haliskilic.github.io/ser2netweb/docs/ ·
Çevrimiçi belgeler: https://haliskilic.github.io/ser2netweb/docs/tr/

---

## English

- **[Guide](user-guide/index.md)** — Full reference, one topic per page: features, installation on every platform, web UI, CLI options, REST API, [AI assistants (MCP)](user-guide/ai-assistants.md) and [in a lab](user-guide/ai-lab.md), cluster & fleet, traffic history, archiving, notifications, security, and updates. ([GUIDE.md](GUIDE.md) keeps the old one-page guide's headings, each linking to its new page.)
- **[Use cases](use-cases/index.md)** — Complete set-ups step by step: [a USB serial device on the network](use-cases/share-serial-port.md), [an RFC 2217 server for virtual COM ports](use-cases/rfc2217-virtual-com.md), [a Modbus RTU↔TCP gateway with MQTT](use-cases/modbus-gateway-mqtt.md), [Modbus points in Home Assistant](use-cases/home-assistant.md), [a console server](use-cases/console-server.md), [lab boards for people, AI assistants and test rigs](use-cases/lab-boards-ai.md), [a CAN bus over Ethernet](use-cases/can-over-ethernet.md).
- **[CAN buses in depth](CAN.md)** — Sharing USB-CAN and SocketCAN adapters over the network, the `ser2netweb-can` client, DBC/ARXML/KCD/SYM decoding, recordings, and benchmarks.
- **[Docker](DOCKER.md)** — Container image, `docker compose`, mapping serial devices and ports, `/data` volume, and upgrades.
- **[Windows](WINDOWS.md)** — Standalone executable, Windows service, winget / Scoop / Chocolatey, and firewall rules.
- **[Linux package repositories](PACKAGES.md)** — Signed APT, DNF, and zypper repositories.
- **[Serial ports on Linux](LINUX-SERIAL.md)** — Permissions (`dialout` / `uucp`), persistent udev names, and troubleshooting.
- **[Virtual COM ports](VIRTUAL-COM.md)** — Exposing a remote serial port as a local COM / tty device.
- **[Moving from ser2net](MIGRATING-FROM-SER2NET.md)** — Importing existing `ser2net.yaml` / `ser2net.conf` configurations.
- **[MQTT, Modbus, Sparkplug B: reference](MODBUS-MQTT.md)** — Topic layouts, Modbus point polling/writing, Sparkplug B payloads, Home Assistant discovery, and the Modbus gateway's settings for several masters.
- **[LDAP / AD and OIDC sign-in](SSO.md)** — Single sign-on against Active Directory, LDAP, or an OpenID Connect provider, and who may sign in.
- **[Reverse proxy](REVERSE-PROXY.md)** — Running behind nginx, Apache, Caddy, Traefik, or IIS.
- **[Monitoring & Syslog](MONITORING.md)** — Ready-to-import Grafana dashboard, Prometheus scrape/alert templates, and RFC 5424 Syslog streaming.
- **[Personal data](PRIVACY.md)** — What is stored locally and what leaves the host.

### Maintainers & Packagers

- **[Packaging](maintainers/PACKAGING.md)** — Dependency floors, compatibility layers, and distribution recipes.
- **[Code signing](maintainers/SIGNING.md)** — Signing the Windows executable in CI/releases.

---

## Türkçe

- **[Rehber](tr/kilavuz/index.md)** — Tam başvuru kılavuzu, her konu bir sayfada: özellikler, tüm platformlarda kurulum, web arayüzü, komut satırı seçenekleri, REST API, [yapay zekâ asistanları (MCP)](tr/kilavuz/ai-assistants.md) ve [laboratuvarda kullanımı](tr/kilavuz/ai-lab.md), küme (cluster) ve filo güncellemeleri, trafik geçmişi, arşivleme, bildirimler, güvenlik ve güncellemeler. ([REHBER.md](tr/REHBER.md) eski tek sayfalık rehberin başlıklarını tutar; her biri yeni sayfasına bağlanır.)
- **[Kullanım örnekleri](tr/use-cases/index.md)** — Adım adım eksiksiz kurulumlar: [ağda bir USB seri cihaz](tr/use-cases/share-serial-port.md), [sanal COM portları için RFC 2217 sunucusu](tr/use-cases/rfc2217-virtual-com.md), [MQTT ile Modbus RTU↔TCP ağ geçidi](tr/use-cases/modbus-gateway-mqtt.md), [Home Assistant'ta Modbus noktaları](tr/use-cases/home-assistant.md), [konsol sunucusu](tr/use-cases/console-server.md), [insanların, asistanların ve test düzeneklerinin paylaştığı laboratuvar kartları](tr/use-cases/lab-boards-ai.md), [Ethernet üzerinden CAN hattı](tr/use-cases/can-over-ethernet.md).
- **[CAN hatları: ayrıntılı rehber](tr/CAN.md)** — USB-CAN ve SocketCAN adaptörlerini ağda paylaşma, `ser2netweb-can` istemcisi, DBC/ARXML/KCD/SYM çözümleme, kayıtlar ve test sonuçları.
- **[Docker](tr/DOCKER.md)** — Container imajı, `docker compose`, seri cihazları ve portları eşleme, `/data` birimi ve yükseltmeler.
- **[Windows](tr/WINDOWS.md)** — Bağımsız çalıştırılabilir dosya, Windows servisi, winget / Scoop / Chocolatey ve güvenlik duvarı kuralları.
- **[Linux paket depoları](tr/PACKAGES.md)** — İmzalı APT, DNF ve zypper depoları.
- **[Linux seri portları](tr/LINUX-SERIAL.md)** — Erişim izinleri (`dialout` / `uucp`), kalıcı udev adları ve sorun giderme.
- **[Sanal COM portları](tr/VIRTUAL-COM.md)** — Uzaktaki bir seri portu yerel bir COM / tty cihazı olarak açma.
- **[ser2net'ten geçiş](tr/MIGRATING-FROM-SER2NET.md)** — Mevcut `ser2net.yaml` / `ser2net.conf` yapılandırmalarını içe aktarma.
- **[MQTT, Modbus, Sparkplug B: başvuru](tr/MODBUS-MQTT.md)** — Topic düzenleri, Modbus noktalarını sorgulama/yazma, Sparkplug B payload'ları, Home Assistant keşfi ve Modbus ağ geçidinin birden çok master için ayarları.
- **[LDAP / AD ve OIDC ile giriş](tr/SSO.md)** — Active Directory, LDAP ya da bir OpenID Connect sağlayıcısına karşı tek oturum açma ve kimin girebileceği.
- **[Reverse proxy](tr/REVERSE-PROXY.md)** — nginx, Apache, Caddy, Traefik ya da IIS arkasında çalıştırma.
- **[İzleme & Syslog](tr/MONITORING.md)** — İçe aktarılmaya hazır Grafana panosu, Prometheus toplama/alarm şablonları ve RFC 5424 Syslog akışı.
- **[Kişisel veriler](tr/PRIVACY.md)** — Nelerin yerelde saklandığı ve bilgisayardan nelerin çıktığı.

### Bakımcılar ve paketleyiciler

- **[Paketleme](tr/maintainers/PACKAGING.md)** — Bağımlılıkların alt sürümleri, uyumluluk katmanları ve dağıtım reçeteleri.
- **[Kod imzalama](tr/maintainers/SIGNING.md)** — Windows'un çalıştırılabilir dosyasını CI'da ve sürümlerde imzalama.
