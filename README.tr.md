[English](README.md) · **Türkçe** · [Web sitesi](https://haliskilic.github.io/ser2netweb/tr/) · [Belgeler](https://haliskilic.github.io/ser2netweb/docs/tr/)

# ser2netweb

[![Lisans: AGPL-3.0](https://img.shields.io/badge/Lisans-AGPL--3.0-blue.svg)](LICENSE) [![Ticari lisans](https://img.shields.io/badge/Ticari-lisans%20mevcut-green.svg)](COMMERCIAL_LICENSE.md) [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/haliskilic)

**ser2netweb seri portları ve CAN hatlarını ağa açar, hepsini bir web sayfasından yönetirsiniz:**
Windows, Linux ve macOS için özgür ve açık kaynak bir köprü; RS-232 / RS-485 ya da USB-serial bir cihaza
(PLC, sayaç, ölçüm cihazı, modem, konsol portu) ya da bir USB-CAN adaptörüne başka bir bilgisayardan erişmesi gereken herkes için.
Klasik ser2net değildir: Corey Minyard'ın [ser2net](https://github.com/cminyard/ser2net)'iyle ilgisi olmayan bağımsız bir projedir ([ayrıntı](#lisans)).

Neden: bir seri cihaz tek bir kabloyla tek bir PC'ye bağlıdır. ser2netweb her porta ağdaki herhangi bir
programın açabileceği bir ağ adresi verir (raw TCP, telnet, RFC 2217, UDP ya da Modbus RTU↔TCP ağ geçidi),
cihaz çıkarılıp yeniden takılınca portu yeniden açar ve yapılandırma dosyasıyla değil, tarayıcıdan ayarlanan bir
servis olarak çalışır.

- **Seri ↔ ağ:** TCP sunucu ya da istemci, UDP, seri↔seri; raw, telnet, RFC 2217; TLS; RS-485.
- **Modbus ve MQTT:** tek RTU hattında birden çok master (Modbus/TCP, TCP üzerinden RTU); noktalar ve satırlar
  MQTT'ye ve [Home Assistant'a](docs/tr/use-cases/home-assistant.md), noktalar Sparkplug B'ye de.
- **CAN hatları:** ağ üzerinden paylaşılan SocketCAN ve Kvaser adaptörleri; trace, DBC sinyalleri, oynatma.
- **Tarayıcıda:** her eşlemenin canlı durumu; cihazın son çıktısıyla açılan seri konsol, hex görünümü,
  kayıtlı komutlar, DTR / RTS (kart sıfırlama) ve BREAK.
- **Trafik geçmişi:** her hattın oturumları ve baytları; aranabilir, dışa aktarılabilir (pcapng, CSV), oynatılabilir.
- **Yapay zekâ asistanları (MCP):** [Claude Code, Cursor ya da VS Code](docs/tr/kilavuz/ai-assistants.md)
  cihaz çıktısını okur; seçilen hatlar ve işlemler için bir token'la [laboratuvar kartlarında da
  çalışır](docs/tr/kilavuz/ai-lab.md). Önce bir insana sorabilir, insan istediği an devralır. Varsayılan olarak kapalıdır.
- **Güvenli varsayılanlar:** siz seçene kadar 127.0.0.1; roller, iki adımlı giriş, LDAP / AD, kimin
  girebileceğine kurallarla karar veren OIDC, TLS.
- **Otomasyon:** OpenAPI'li REST API, Prometheus metrikleri, Syslog; webhook ya da e-postayla bildirimler,
  parolasız Microsoft 365 ile de.
- **Çok düğüm:** tek tabloda LAN cluster, tek tıkla kurulan doğrulanmış güncellemeler, filo güncellemeleri.

![Pano: seri portu, ağ adresi, durumu, istemcileri ve trafiğiyle eşlemeler](docs/screenshots/tr/02-dashboard.png)

## Kurulum

| Sistem | Komut |
|---|---|
| Windows 10/11, Server 2016+ | `winget install haliskilic.ser2netweb` ya da [`.exe`](https://github.com/haliskilic/ser2netweb/releases/latest) (`--install-service`) |
| Windows, Scoop | `scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket`, sonra `scoop install haliskilic/ser2netweb` |
| macOS, Linux (Homebrew) | `brew trust haliskilic/tap`, sonra `brew install haliskilic/tap/ser2netweb` |
| Docker (amd64, arm64, arm/v7) | `docker compose up -d` (önce [docker-compose.yml](docker-compose.yml)'de `devices:` ve `ports:` ayarlayın) |
| Python 3.10+ olan her işletim sistemi | `pipx install ser2netweb` |

Debian, Ubuntu, 64 bit Raspberry Pi OS (APT):
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update && sudo apt install ser2netweb && sudo systemctl enable --now ser2netweb
```
Fedora, RHEL, AlmaLinux, Rocky 8+ (DNF; openSUSE'nin zypper komutları: [docs/tr/PACKAGES.md](docs/tr/PACKAGES.md)):
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb && sudo systemctl enable --now ser2netweb
```
İmza anahtarı: `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799`. Chocolatey, AUR, Snap, bağımsız
çalıştırılabilir dosyalar: [bütün kurulum yolları](https://haliskilic.github.io/ser2netweb/tr/#install).

## 3 adımda ilk çalıştırma

1. **Başlatın:** `ser2netweb` web arayüzünün adresini ve portunu konsolda sorar; paketler ile Linux ve
   macOS servisleri sormadan `127.0.0.1:8080`'de başlar, Windows servisi kurulurken bir kez sorar ([Linux'ta seri portlar](docs/tr/LINUX-SERIAL.md)).
2. **Web arayüzünü açın** ve ilk ekranda admin parolasını belirleyin.
3. **Eşleme ekleyin:** seri port (`COM3`, `/dev/ttyUSB0`), baud hızı ve `4001` gibi bir TCP portu. Cihaz
   artık TCP bağlantısı açan her program için `HOST:4001`'de.

## Daha fazlası

[Kullanım örnekleri](https://haliskilic.github.io/ser2netweb/tr/#use-cases) · [ser2net, socat,
com0com ve cihaz sunucularıyla karşılaştırma](https://haliskilic.github.io/ser2netweb/tr/#compare) · [SSS](https://haliskilic.github.io/ser2netweb/tr/#faq) ·
[Belgeler](https://haliskilic.github.io/ser2netweb/docs/tr/) ([docs/README.md](docs/README.md),
[rehber](docs/tr/kilavuz/index.md)) · [Değişiklikler](CHANGELOG.md) · [Güvenlik](SECURITY.md) · [Katkı](CONTRIBUTING.md)

## Lisans

[GNU AGPL-3.0](LICENSE) ya da kapalı kaynak ürünler, cihazlar ve SaaS için [ticari lisans](COMMERCIAL_LICENSE.md);
`ser2netweb-can` istemcisi MIT lisanslıdır. Katkılar: tek seferlik bir
[Katkıcı Lisans Sözleşmesi](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823). © 2026 Halis KILIÇ ·
[Sponsor olun](https://github.com/sponsors/haliskilic) · [Bir kahve ısmarlayın](https://buymeacoffee.com/haliskilic)

> **Klasik ser2net değildir:** ser2netweb (2.9.x'e kadar adı `ser2net`'ti) bağımsız bir Python projesidir;
> Corey Minyard'ın [ser2net](https://github.com/cminyard/ser2net)'iyle bağlantısı yoktur ve ondan türetilmemiştir,
> yalnızca onun yapılandırma dosyalarını içe aktarabilir. Ticari lisans yalnızca bu projeyi kapsar.
