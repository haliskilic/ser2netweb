# ser2netweb Documentation / Belgeler

Online documentation / Çevrimiçi belgeler: https://haliskilic.github.io/ser2netweb/docs/

---

## English

- **[Guide](GUIDE.md)** — Full reference: features, installation on every platform, web UI, CLI options, REST API, cluster & fleet, traffic history, archiving, security, and updates.
- **[CAN buses](CAN.md)** — Sharing USB-CAN and SocketCAN adapters over the network, the `ser2netweb-can` client, DBC/ARXML/KCD/SYM decoding, recordings, and benchmarks.
- **[Docker](DOCKER.md)** — Container image, `docker compose`, mapping serial devices and ports, `/data` volume, and upgrades.
- **[Windows](WINDOWS.md)** — Standalone executable, Windows service, winget / Scoop / Chocolatey, and firewall rules.
- **[Linux package repositories](PACKAGES.md)** — Signed APT, DNF, and zypper repositories.
- **[Serial ports on Linux](LINUX-SERIAL.md)** — Permissions (`dialout` / `uucp`), persistent udev names, and troubleshooting.
- **[Virtual COM ports](VIRTUAL-COM.md)** — Exposing a remote serial port as a local COM / tty device.
- **[Moving from ser2net](MIGRATING-FROM-SER2NET.md)** — Importing existing `ser2net.yaml` / `ser2net.conf` configurations.
- **[MQTT, Modbus, Sparkplug B](MODBUS-MQTT.md)** — Topic layouts, Modbus point polling/writing, and Sparkplug B payloads.
- **[LDAP / AD and OIDC sign-in](SSO.md)** — Single sign-on against Active Directory, LDAP, or an OpenID Connect provider.
- **[Reverse proxy](REVERSE-PROXY.md)** — Running behind nginx, Apache, Caddy, Traefik, or IIS.
- **[Monitoring & Syslog](MONITORING.md)** — Ready-to-import Grafana dashboard, Prometheus scrape/alert templates, and RFC 5424 Syslog streaming.
- **[Personal data](PRIVACY.md)** — What is stored locally and what leaves the host (English & Turkish).

### Maintainers & Packagers

- **[Packaging](maintainers/PACKAGING.md)** — Dependency floors, compatibility layers, and distribution recipes.
- **[Code signing](maintainers/SIGNING.md)** — Signing the Windows executable in CI/releases.

---

## Türkçe

- **[Rehber](tr/REHBER.md)** — Tam başvuru kılavuzu: özellikler, tüm platformlarda kurulum, web arayüzü, komut satırı seçenekleri, REST API, küme (cluster) ve filo güncellemeleri, trafik geçmişi, arşivleme ve güvenlik.
- **[Kişisel veriler](PRIVACY.md)** — Nelerin saklandığı ve makineden nelerin çıktığı (İngilizce ve Türkçe).

Diğer uzmanlık kılavuzları (İngilizce):

- [CAN hatları](CAN.md) · [Docker](DOCKER.md) · [Windows](WINDOWS.md) · [Linux paket depoları](PACKAGES.md) · [Linux seri portları](LINUX-SERIAL.md)
- [Sanal COM portları](VIRTUAL-COM.md) · [ser2net'ten geçiş](MIGRATING-FROM-SER2NET.md) · [MQTT, Modbus, Sparkplug B](MODBUS-MQTT.md) · [LDAP / AD ve OIDC](SSO.md) · [Reverse proxy](REVERSE-PROXY.md) · [İzleme & Syslog](MONITORING.md)
- Bakımcılar / Paketleyiciler: [Paketleme](maintainers/PACKAGING.md) · [Kod imzalama](maintainers/SIGNING.md)
