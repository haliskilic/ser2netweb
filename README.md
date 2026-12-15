<!-- ser2netweb — README (Türkçe / varsayılan). English: README.en.md -->

**🌐 [Türkçe](README.md) · [English](README.en.md) · [Web Sitesi ve Belgeler](https://haliskilic.github.io/ser2netweb/tr/)**

# ser2netweb

[![Lisans: AGPL-3.0](https://img.shields.io/badge/Lisans-AGPL--3.0-blue.svg)](LICENSE) [![Ticari lisans](https://img.shields.io/badge/Ticari-lisans%20mevcut-green.svg)](COMMERCIAL_LICENSE.md) [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/haliskilic)

**Seri portları ve CAN hatlarını ağa açan, web arayüzünden yönetilen köprü.** Çapraz-platform
(Linux ve Windows), saf Python; web arayüzü, REST API, LAN cluster ve trafik geçmişiyle gelir.

![Pano: eşlemeler, canlı durum, arama ve toplu işlemler, LAN cluster paneli](docs/screenshots/tr/02-dashboard.png)

## Nedir

Endüstriyel cihazlar, PLC'ler, ölçüm aletleri, modemler ve konsol portları seri
(RS-232/485, USB-serial) ya da CAN üzerinden haberleşir. **ser2netweb** yerel seri portları
TCP/UDP uç noktalarına (raw, telnet, RFC 2217 veya Modbus RTU↔TCP) köprüler ve USB-CAN /
SocketCAN adaptörlerini ağa açar — hepsi parola korumalı bir web arayüzünden ya da REST API'den
yönetilir, bağlantı ve cihaz kopmalarından kendiliğinden toparlanır.

Tipik kullanımlar: bir sunucudaki USB-serial cihazları ağdaki uygulamalara açmak, SCADA /
Modbus-RTU hatlarını uzak istemcilere veya MQTT'ye köprülemek, switch/router/gömülü kart
konsollarına ağdan erişmek ve laboratuvardaki CAN hatlarını paylaşmak.

> **ser2netweb** (2.9.x'e kadar adı `ser2net`'ti) bağımsız bir Python projesidir. Corey
> Minyard'ın GPL-2.0 lisanslı [ser2net](https://github.com/cminyard/ser2net)'iyle bir
> bağlantısı yoktur ve ondan türetilmemiştir; yalnızca onun yapılandırma dosyalarını içe
> aktarabilir. Ticari lisans yalnızca bu projeyi kapsar.

## Bir bakışta özellikler

- **Seri ↔ ağ:** TCP sunucu ve dışarı bağlanan istemci (yedek hedefli), UDP, seri↔seri köprü,
  eşleme başına TLS, raw / telnet / RFC 2217, RS-485 otomatik RTS, port havuzları, tek yazan /
  salt-okunur dinleyici, sanal COM ([VIRTUAL-COM](docs/VIRTUAL-COM.md)) ve klasik `ser2net`
  içe aktarma ([MIGRATING-FROM-SER2NET](docs/MIGRATING-FROM-SER2NET.md)).
- **Modbus ve MQTT:** çok master'lı Modbus RTU↔TCP ağ geçidi, güvenli yazmalı MQTT /
  Sparkplug B edge modu ve seri satır MQTT yayınlama ([MODBUS-MQTT](docs/MODBUS-MQTT.md)).
- **CAN hatları:** ağda paylaşılan SocketCAN (Linux) ve Kvaser CANlib (Windows) adaptörleri,
  canlı trace, DBC/ARXML/KCD/SYM çözme, rest-bus simülasyonu, kayıt/yeniden oynatma, USB/IP
  ödünç verme ve MIT lisanslı `ser2netweb-can` istemcisi ([CAN rehberi](docs/CAN.md)).
- **Trafik geçmişi ve web konsol:** hat başına döngüsel, hash zincirli geçmiş; arama, Modbus
  çözümleme, dışa aktarma (metin, CSV, pcapng, candump, BLF), sanal yeniden oynatma ve klasör,
  SFTP, FTPS, SMB, WebDAV veya S3 arşivleme; tarayıcıda xterm.js konsol, komut dizileri,
  XMODEM/YMODEM, içerik uyarıları ve U-Boot önyükleyici ortamı.
- **İşletim ve güvenlik:** Türkçe/İngilizce web arayüzü, canlı/varsayılan ayar ayrımı,
  değişiklik geçmişi, REST API (OpenAPI 3.0 + kapsamlı token'lar), LAN cluster ve filo
  güncellemeleri, Prometheus `/metrics`, webhook/e-posta bildirimleri, RBAC, TOTP iki adımlı
  giriş, LDAP/AD ve OIDC tek oturum ([SSO](docs/SSO.md)), reverse proxy desteği
  ([REVERSE-PROXY](docs/REVERSE-PROXY.md)).

Tüm ayrıntılar: [docs/tr/REHBER.md](docs/tr/REHBER.md).

## Ekran görüntüleri

| Pano | Web konsol |
|---|---|
| ![Pano](docs/screenshots/tr/02-dashboard.png) | ![Web konsol](docs/screenshots/tr/05-console.png) |

| CAN canlı trace | Trafik geçmişi |
|---|---|
| ![CAN canlı trace](docs/screenshots/tr/can-02-trace.png) | ![Trafik geçmişi](docs/screenshots/tr/08-history.png) |

## Kurulum

En yaygın dört yol aşağıdadır — Homebrew, AUR, Snap, tek dosyalık Linux ikilisi, pipx/pip ve
çevrimdışı kaynak kurulumu [Kurulum & Çalıştırma](docs/tr/REHBER.md#kurulum--çalıştırma)
bölümünde (ve [proje sitesinde](https://haliskilic.github.io/ser2netweb/tr/)) yer alır.

**Windows** (10/11, Server 2016+):
```powershell
winget install haliskilic.ser2netweb
ser2netweb                                  # ilk açılış web arayüzünün adresini sorar
```
Ya da [GitHub Releases](https://github.com/haliskilic/ser2netweb/releases)'tan
`ser2netweb-windows-x64.exe` (`--install-service` Windows servisi kurar; Scoop, Chocolatey,
güvenlik duvarı: [docs/WINDOWS.md](docs/WINDOWS.md)).

**Debian, Ubuntu, Raspberry Pi OS (APT):**
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update && sudo apt install ser2netweb
sudo systemctl enable --now ser2netweb
```

**Fedora, RHEL, AlmaLinux, Rocky 8+, openSUSE (DNF / zypper):**
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb                 # openSUSE: bkz. docs/PACKAGES.md
sudo systemctl enable --now ser2netweb
```
Depo imzalama anahtarı parmak izi: `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`
([docs/PACKAGES.md](docs/PACKAGES.md)).

**Docker** (amd64, arm64, arm/v7):
```bash
docker compose up -d                        # önce docker-compose.yml'de devices: ve ports: düzenleyin
```
İmaj: `ghcr.io/haliskilic/ser2netweb:latest` (Docker Hub'da `haliskilic/ser2netweb`;
ayrıntılar: [docs/DOCKER.md](docs/DOCKER.md)).

## Hızlı başlangıç

1. **Başlatın.** İlk etkileşimli çalıştırma dinleme adresini ve portunu sorar (varsayılan
   `8080`); servis kurulumları `127.0.0.1:8080`'de dinler.
2. **Admin parolasını belirleyin** (ilk ekranda ya da konsoldan:
   `ser2netweb --set-password admin`).
3. **Eşleme ekleyin:** seri portu (`COM3`, `/dev/ttyUSB0`, …), baud hızını ve TCP portunu
   (ör. `4001`) seçip kaydedin.

Linux'ta servis dışı kullanım için seri port grubu (`dialout` / `uucp`) gerekir:
[docs/LINUX-SERIAL.md](docs/LINUX-SERIAL.md). Ağ adresinde dinlerken TLS açın:
[Güvenlik](docs/tr/REHBER.md#güvenlik). Tüm komut satırı seçenekleri için `ser2netweb --help`
([başvuru](docs/tr/REHBER.md#komut-satırı-seçenekleri)).

## Belgeler

- **[Belge dizini](docs/README.md)** — tüm konu rehberleri (CAN, Docker, Windows, APT/DNF
  depoları, Linux seri portları, sanal COM, Modbus/MQTT, SSO, reverse proxy, gizlilik,
  paketleme, kod imzalama).
- **[Tam Kullanıcı Rehberi](docs/tr/REHBER.md)** ([English Guide](docs/GUIDE.md)) ·
  **[Çevrimiçi belgeler](https://haliskilic.github.io/ser2netweb/docs/tr/)**
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md) ·
  [SECURITY.md](SECURITY.md) · [ROADMAP.md](ROADMAP.md)

## Lisans ve Destek

ser2netweb **çift lisanslıdır**: [GNU AGPL-3.0](LICENSE) ya da AGPL-3.0 yükümlülükleri
olmadan kapalı kaynak ürün, cihaz veya SaaS için **ticari lisans**
([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md), **mail@haliskilic.com.tr**).
`ser2netweb-can` istemcisi MIT lisanslıdır. Üçüncü parti bildirimleri:
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md). Katkılar tek seferlik
[Katkıcı Lisans Sözleşmesi](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823)
ile kabul edilir.

Telif © 2026 Halis KILIÇ.

ser2netweb işine yarıyorsa **[GitHub Sponsors üzerinden destek olabilir](https://github.com/sponsors/haliskilic)**
veya **[bir kahve ısmarlayabilirsin](https://buymeacoffee.com/haliskilic)**.
