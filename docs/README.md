# ser2netweb Documentation / Belgeler

Online documentation / Çevrimiçi belgeler: https://haliskilic.github.io/ser2netweb/docs/

---

## English

- **[Guide](user-guide/index.md)** — Full reference, one topic per page: features, installation on every platform, web UI, CLI options, REST API, cluster & fleet, traffic history, archiving, security, and updates. ([GUIDE.md](GUIDE.md) keeps the old one-page guide's headings, each linking to its new page.)
- **[Use cases](use-cases/index.md)** — Complete set-ups step by step: [a USB serial device on the network](use-cases/share-serial-port.md), [an RFC 2217 server for virtual COM ports](use-cases/rfc2217-virtual-com.md), [a Modbus RTU↔TCP gateway with MQTT](use-cases/modbus-gateway-mqtt.md), [a console server](use-cases/console-server.md), [a CAN bus over Ethernet](use-cases/can-over-ethernet.md).
- **[CAN buses in depth](CAN.md)** — Sharing USB-CAN and SocketCAN adapters over the network, the `ser2netweb-can` client, DBC/ARXML/KCD/SYM decoding, recordings, and benchmarks.
- **[Docker](DOCKER.md)** — Container image, `docker compose`, mapping serial devices and ports, `/data` volume, and upgrades.
- **[Windows](WINDOWS.md)** — Standalone executable, Windows service, winget / Scoop / Chocolatey, and firewall rules.
- **[Linux package repositories](PACKAGES.md)** — Signed APT, DNF, and zypper repositories.
- **[Serial ports on Linux](LINUX-SERIAL.md)** — Permissions (`dialout` / `uucp`), persistent udev names, and troubleshooting.
- **[Virtual COM ports](VIRTUAL-COM.md)** — Exposing a remote serial port as a local COM / tty device.
- **[Moving from ser2net](MIGRATING-FROM-SER2NET.md)** — Importing existing `ser2net.yaml` / `ser2net.conf` configurations.
- **[MQTT, Modbus, Sparkplug B: reference](MODBUS-MQTT.md)** — Topic layouts, Modbus point polling/writing, and Sparkplug B payloads.
- **[LDAP / AD and OIDC sign-in](SSO.md)** — Single sign-on against Active Directory, LDAP, or an OpenID Connect provider.
- **[Reverse proxy](REVERSE-PROXY.md)** — Running behind nginx, Apache, Caddy, Traefik, or IIS.
- **[Monitoring & Syslog](MONITORING.md)** — Ready-to-import Grafana dashboard, Prometheus scrape/alert templates, and RFC 5424 Syslog streaming.
- **[Personal data](PRIVACY.md)** — What is stored locally and what leaves the host (English & Turkish).

### Maintainers & Packagers

- **[Packaging](maintainers/PACKAGING.md)** — Dependency floors, compatibility layers, and distribution recipes.
- **[Code signing](maintainers/SIGNING.md)** — Signing the Windows executable in CI/releases.

---

## Türkçe

- **[Rehber](tr/kilavuz/index.md)** — Tam başvuru kılavuzu, her konu bir sayfada: özellikler, tüm platformlarda kurulum, web arayüzü, komut satırı seçenekleri, REST API, küme (cluster) ve filo güncellemeleri, trafik geçmişi, arşivleme ve güvenlik. ([REHBER.md](tr/REHBER.md) eski tek sayfalık rehberin başlıklarını tutar; her biri yeni sayfasına bağlanır.)
- **[Kullanım örnekleri](tr/use-cases/index.md)** — Adım adım eksiksiz kurulumlar: [ağda bir USB seri cihaz](tr/use-cases/share-serial-port.md), [sanal COM portları için RFC 2217 sunucusu](tr/use-cases/rfc2217-virtual-com.md), [MQTT ile Modbus RTU↔TCP ağ geçidi](tr/use-cases/modbus-gateway-mqtt.md), [konsol sunucusu](tr/use-cases/console-server.md), [Ethernet üzerinden CAN hattı](tr/use-cases/can-over-ethernet.md).
- **[Kişisel veriler](PRIVACY.md)** — Nelerin saklandığı ve makineden nelerin çıktığı (İngilizce ve Türkçe).

Diğer uzmanlık kılavuzları (İngilizce):

- [CAN hatları: ayrıntılı rehber](CAN.md) · [Docker](DOCKER.md) · [Windows](WINDOWS.md) · [Linux paket depoları](PACKAGES.md) · [Linux seri portları](LINUX-SERIAL.md)
- [Sanal COM portları](VIRTUAL-COM.md) · [ser2net'ten geçiş](MIGRATING-FROM-SER2NET.md) · [MQTT, Modbus, Sparkplug B: başvuru](MODBUS-MQTT.md) · [LDAP / AD ve OIDC](SSO.md) · [Reverse proxy](REVERSE-PROXY.md) · [İzleme & Syslog](MONITORING.md)
- Bakımcılar / Paketleyiciler: [Paketleme](maintainers/PACKAGING.md) · [Kod imzalama](maintainers/SIGNING.md)
