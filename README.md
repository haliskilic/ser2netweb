<!-- ser2netweb — README (Türkçe / varsayılan). English: README.en.md -->

**🌐 [Türkçe](README.md) · [English](README.en.md)**

# ser2netweb

[![Lisans: AGPL-3.0](https://img.shields.io/badge/Lisans-AGPL--3.0-blue.svg)](LICENSE) [![Ticari lisans](https://img.shields.io/badge/Ticari-lisans%20mevcut-green.svg)](COMMERCIAL_LICENSE.md) [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-db61a2?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/haliskilic)

**Seri portları ağa açan, web arayüzünden yönetilen köprü.** Çapraz-platform (Windows +
Linux) ve saf Python; web arayüzü, REST API ve LAN cluster ile gelir, 3.2'den beri CAN
hatlarını da ağa açar.

![Pano: eşlemeler, canlı durum, arama ve toplu işlemler, LAN cluster paneli](docs/screenshots/tr/02-dashboard.png)

## 📌 Nedir

Endüstriyel cihazlar, PLC'ler, ölçüm aletleri, GPS alıcıları, modemler ve konsol portları
çoğunlukla seri (RS-232/485, USB-serial) haberleşir. ser2netweb her seri portu bir TCP ya da
UDP uç noktasına köprüler; böylece ağdaki her bilgisayar cihaza ulaşır: raw, telnet,
RFC 2217 ya da Modbus RTU↔TCP ağ geçidi olarak. Her şeyi parola korumalı bir web
arayüzünden ya da REST API'den ayarlarsınız; aynı LAN'daki düğümler bütün eşlemelerini tek
tabloda gösterir. 3.2'den beri bir USB-CAN adaptörü de aynı şekilde, geliştiricilerin ağ
üzerinden kullandığı bir CAN hattı olarak paylaşılır.

Tipik kullanımlar: bir sunucuya bağlı onlarca USB-serial cihazı ağdaki uygulamalara açmak,
SCADA / Modbus-RTU cihazlarını uzak istemcilere ulaştırmak, cihaz konsollarına (switch,
router, gömülü kart) ağdan erişmek, laboratuvardaki CAN hattını geliştiricilere açmak.

> **ser2netweb** (2.9.x'e kadar adı ser2net'ti) bağımsız bir Python projesidir. Corey
> Minyard'ın GPL-2.0 lisanslı [ser2net](https://github.com/cminyard/ser2net)'iyle bir
> bağlantısı yoktur ve ondan türetilmemiştir; yalnızca onun klasik yapılandırma dosyalarını
> içe aktarabilir. Ticari lisans yalnızca bu projeyi kapsar.

## ✨ Bir bakışta özellikler

Her özellik tek satırda; her grubun bağlantısı [rehberdeki](docs/tr/REHBER.md) ayrıntılara
götürür.

**Seri ↔ ağ** · [ayrıntılar](docs/tr/REHBER.md#seri-port-ve-ağ)
- **Modlar:** TCP sunucu, TCP istemci (dışarı bağlanma, yedek hedeflerle), UDP (yanıt
  adresi, ek hedefler, broadcast) ve seri↔seri köprü; TCP eşlemelerinde isteğe bağlı TLS.
- **Protokoller:** raw, telnet (8-bit temiz), RFC 2217 (istemciden canlı baud, parity ve
  akış kontrolü değişikliği, BREAK) ve Modbus RTU↔TCP ağ geçidi.
- **Seri ayarlar:** her baud hızı, data ve stop bitleri, parity, akış kontrolü, açılışta
  RTS / DTR, RS-485 otomatik RTS (Linux).
- **Portlar:** kalıcı `/dev/serial/by-id` adlarıyla canlı port listesi, USB kimliğiyle
  bulunan cihaz, port kilitleme (flock, özel açma, UUCP kilit dosyaları).
- **Kendiliğinden toparlanma:** eksik cihaz ya da meşgul dinleyici yeniden denenir, nedeni
  panoda görünür; TCP keepalive ölü bağlantıları düşürür; boşta kalma ve en uzun bağlantı
  süresi sınırları.
- **Erişim:** IPv4 ve IPv6, eşleme başına izinli IP'ler, yüksek-öncelikli istemciler, max
  bağlantı, eski-kullanıcıyı-at, salt-okunur, banner.
- **Cihazı paylaşma:** paketleme, tek yazan ve salt-okunur dinleyiciler, portu yalnızca bir
  istemci bağlıyken açma, port havuzları (klasik ser2net'in rotator'ları).
- **İstemcide sanal COM port** (pySerial, ttynvt, socat, com0com): [VIRTUAL-COM](docs/VIRTUAL-COM.md).
- **Klasik ser2net'ten geçiş:** `ser2net.yaml` / `ser2net.conf` önizlemeyle içe aktarılır:
  [MIGRATING-FROM-SER2NET](docs/MIGRATING-FROM-SER2NET.md).

**Web arayüzü** · [ayrıntılar](docs/tr/REHBER.md#web-arayüzü), [kullanım](docs/tr/REHBER.md#kullanım)
- Tek ekranda onlarca eşleme: canlı durum, arama, filtreler, toplu başlat / durdur, kopyala.
- Tarayıcıda seri konsol (xterm.js) ve iki yönü de gösteren canlı hex görünümü.
- Türkçe ve İngilizce; ayarlar, yedekler, dışa / içe aktarma tarayıcıdan.
- Eşlemelerin ve CAN hatlarının değişiklikleri varsayılan olarak kaydedilene kadar canlıdır:
  bir etiket, varsayılandan farklar, *Varsayılan olarak kaydet* ve *Varsayılana dön* (3.4).

**REST API** · [ayrıntılar](docs/tr/REHBER.md#rest-api)
- `/api/v1` altında JSON; bearer token'lar (roller, süre sonu, kişisel token'lar), OpenAPI
  3.0, JSON merge patch, deneme çalıştırmalı toplu içe aktarma.

**LAN cluster** · [ayrıntılar](docs/tr/REHBER.md#rest-api-ve-lan-cluster), [güvenlik](docs/tr/REHBER.md#lan-cluster)
- Düğümler birbirini bulur (imzalı UDP broadcast) ve bütün düğümlerin eşlemelerini tek
  tabloda gösterir; başka düğümlerin eşlemeleri buradan başlatılır, durdurulur, düzenlenir;
  yönlendirilmiş ağlarda düğümler elle de eklenir.

**Gözlemlenebilirlik ve trace** · [ayrıntılar](docs/tr/REHBER.md#gözlemlenebilirlik-ve-trace)
- Eşleme başına trafik trace'i ve süreli kayıt, Prometheus `/metrics`, denetim kaydı, canlı
  log, Gelen / Giden / düşürülen sayaçları.

**Bildirimler** · [ayrıntılar](docs/tr/REHBER.md#bildirimler)
- Webhook (JSON, Slack, Teams, Discord, Telegram) ve e-posta: cihaz kayboldu ya da döndü,
  veri gelmiyor, bağlantı koptu, düğüm çevrimdışı, sertifikanın süresi doluyor, saat atladı
  ve daha fazlası.

**Güncellemeler (3.3)** · [ayrıntılar](docs/tr/REHBER.md#güncellemeler)
- Günde bir kez yeni sürüm kontrolü; bulunan sürüm, bu kurulum türünün komutuyla birlikte
  admin'lere gösterilir; kaynak GitHub ya da bir ağ klasörü / yerel ayna; varsayılan açık,
  Ayarlar'dan kapatılır ([ne gönderdiği](docs/PRIVACY.md#host-dışına-neler-çıkar)).
- Kendini güncelleyebilen kurulumlarda (Windows exe'si ve servisi, Linux ikili dosyası, pip)
  tek tıkla kurulur: indirilir, GitHub'ın sağlama değerleri ve onaylarıyla (attestation)
  karşılaştırılır; bir serviste yeni sürüm önceki gibi çalışmazsa önceki sürüm geri konur.
- [Filo güncellemeleri](docs/tr/REHBER.md#filo-güncellemeleri) (3.5): tek sayfa bu düğümü,
  LAN cluster'ın ve uzak düğümlerin (adres ve kapsamlı bir token'la eklenir, sertifikası
  sabitlenir) güncellemelerini gösterir ve yapar: kontrol, onay, kurulum ya da önce bir
  düğüm, hatada durarak dağıtım.

**Modbus ve MQTT** · [ayrıntılar](docs/tr/REHBER.md#modbus-ve-mqtt), [başvuru](docs/MODBUS-MQTT.md)
- **Modbus ağ geçidi:** tek RTU hattında birden çok Modbus/TCP master, yanıt vermeyen
  slave için `0x0B` exception'ı, salt-okunur, birim yönlendirme.
- **Edge modu:** Modbus noktaları okunur, MQTT'ye ya da Sparkplug B edge node olarak
  yayınlanır; MQTT'den yazmalar sınırlarla, darbelerle ve güvenli çıkış değerleriyle.
- **MQTT yayınlama:** seri satırları; TLS, MQTT 5, retained veri, `<topic>/tx` ile yazma,
  poll string.

**Güvenlik ve hesaplar** · [ayrıntılar](docs/tr/REHBER.md#güvenlik-ve-hesaplar), [güvenlik](docs/tr/REHBER.md#güvenlik)
- Arayüz varsayılan olarak 127.0.0.1'de; parolalar (scrypt), iki adımlı giriş (TOTP), CSRF,
  giriş sınırları, yönetim TLS'i (yüklenen ya da self-signed), istemci sertifikalı eşleme TLS'i.
- `admin` / `operator` / `viewer` rolleri; LDAP / Active Directory ve OIDC tek oturum
  ([SSO](docs/SSO.md)); [reverse proxy](docs/REVERSE-PROXY.md) arkasında.

**CAN hatları (3.2)** · [ayrıntılar](docs/tr/REHBER.md#can-hatları), [CAN rehberi](docs/CAN.md)
- USB-CAN adaptörleri (Linux'ta SocketCAN, Windows'ta Kvaser CANlib) ağa açılır: canlı trace,
  kilitlerle gönderme, teşhis, bit zamanlaması, DBC sinyalleri, rest-bus simülasyonu,
  alarmlar, MQTT, kayıt ve yeniden oynatma.
- `ser2netweb-can` istemcisi (MIT, PyPI'de): candump ve cansend benzeri komutlar, python-can
  arayüzü, vcan ve Kvaser köprüleri; socketcand, SLCAN, cannelloni ve pcapng servisleri;
  adaptörü USB/IP üzerinden ödünç verme.
- İki Kvaser Leaf v3 ile denendi (Linux ve Windows): 10 kbit/s – 1 Mbit/s klasik CAN,
  1 Mbit/s / 8 Mbit/s'e kadar CAN FD ([sonuçlar](docs/CAN.md#the-kvaser-leaf-v3-in-practice)).

**Trafik geçmişi ve yeniden oynatma (3.6)** · [ayrıntılar](docs/tr/REHBER.md#trafik-geçmişi), [gizlilik](docs/PRIVACY.md#türkçe)
- Her eşleme ve CAN hattı oturumlarının, olaylarının ve trafiğinin döngüsel, hash zincirli
  bir geçmişini tutar (varsayılan hat başına 100 MB): süzülür ve aranır, Modbus çözülmüş
  görünür, indirilir (metin, CSV, pcapng, candump, BLF …), cluster ve filo genelinde okunur,
  bir klasöre, SFTP, FTPS, SMB, WebDAV ya da S3'e gönderilir.
- Bir aralık bir TCP portunda sanal cihaz olarak (zamanlı ya da istek/yanıt), bir CAN
  hattının çerçeveleri hatta yeniden oynatılır.
- [Değişiklik geçmişi](docs/tr/REHBER.md#değişiklik-geçmişi): her yapılandırma sürümü, kimin
  neyi değiştirdiği ve tek bir eşlemenin ya da CAN hattının geri yüklenmesi.
- Sunucuda çalışan [konsol komutları ve diziler](docs/tr/REHBER.md#konsol-komutları-ve-diziler)
  (XMODEM / YMODEM de), [trafik içeriği uyarıları](docs/tr/REHBER.md#trafik-içeriği-uyarıları)
  ve U-Boot kartlarının [önyükleyici ortamı](docs/tr/REHBER.md#önyükleyici-ortamı) (önizleme).

**Paketler ve platformlar** · [ayrıntılar](docs/tr/REHBER.md#paketler-ve-platformlar)
- Windows ve Linux binary'leri, `.deb` / `.rpm` ve imzalı APT / DNF depoları, winget, Scoop,
  Chocolatey, Homebrew, AUR, Snap, PyPI ve Docker (amd64, arm64, arm/v7); kaynaktan,
  çevrimdışı, Python 3.10–3.15 ile.

## 🚀 Kurulum

Platform başına bir blok; bütün yollar, neyi nereye kurdukları ve veriyi nerede tuttukları:
[Kurulum & Çalıştırma](docs/tr/REHBER.md#kurulum--çalıştırma).

**Windows** (10/11, Server 2016 ya da daha yenisi):
```powershell
winget install haliskilic.ser2netweb        # ya da Scoop / Chocolatey, bkz. rehber
ser2netweb                                  # ilk çalıştırma web arayüzünün adresini sorar
```
Ya da [GitHub Releases](https://github.com/haliskilic/ser2netweb/releases)'tan tek dosyalık
`ser2netweb-windows-x64.exe`. Servis olarak (yönetici komut isteminde):
`ser2netweb-windows-x64.exe --install-service`; güvenlik duvarı kuralı ve yükseltmeler:
[docs/WINDOWS.md](docs/WINDOWS.md).

**Debian, Ubuntu, Raspberry Pi OS (64-bit)**, APT deposundan:
```bash
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update
sudo apt install ser2netweb
sudo systemctl enable --now ser2netweb             # kurulum servisi kendisi başlatmaz
```

**Fedora, RHEL, AlmaLinux, Rocky 8+, openSUSE**, DNF / zypper deposundan:
```bash
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb
# openSUSE
sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc
sudo zypper addrepo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo zypper refresh
sudo zypper install ser2netweb
sudo systemctl enable --now ser2netweb             # kurulum servisi kendisi başlatmaz
```
Depolar `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799` anahtarıyla imzalıdır; yalnızca
bu parmak iziyle onaylayın. Güncelleme, kaldırma ve denetimler:
[docs/PACKAGES.md](docs/PACKAGES.md).

**glibc ≥ 2.28 olan her Linux** (x86_64, arm64): systemd servisi olarak standalone binary.
Bir sürümün `ser2netweb-linux-x64` (ya da `-arm64`), `ser2netweb-standalone.service`,
`ser2netweb-install.sh` ve `SHA256SUMS` dosyalarını bir klasöre indirin, sonra:
```bash
sudo sh ser2netweb-install.sh                         # web arayüzü 127.0.0.1:8080'de
sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080   # ya da ağda (orada TLS kullanın)
```
<details><summary>Elle aynısı</summary>

```bash
sudo install -m 0755 ser2netweb-linux-x64 /usr/local/bin/ser2netweb
sudo useradd --system --user-group --home-dir /var/lib/ser2netweb -M -s /usr/sbin/nologin ser2netweb
sudo cp ser2netweb-standalone.service /etc/systemd/system/ser2netweb.service
sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
```
</details>

**Docker** (amd64, arm64, arm/v7):
```bash
docker compose up -d        # önce docker-compose.yml'deki `devices:` ve `ports:` kısmını düzenleyin
```
İmaj `ghcr.io/haliskilic/ser2netweb:latest` (ya da `:3.6`, `:3.6.0`); Docker Hub'da da
`haliskilic/ser2netweb` olarak var. `docker run`, cihazlar ve portlar:
[docs/DOCKER.md](docs/DOCKER.md).

**macOS, Arch, Snap, pip:**
```bash
brew trust haliskilic/tap && brew install haliskilic/tap/ser2netweb   # macOS, Linux
yay -S ser2netweb-bin                                                 # Arch Linux (AUR)
sudo snap install ser2netweb                                          # Snap: USB seri adaptörler
pipx install ser2netweb                                               # her işletim sistemi, Python 3.10+
```
Her birinin servisi ya da arayüzleri için bir adım daha var:
[Homebrew](docs/tr/REHBER.md#homebrew-macos-linux), [AUR](docs/tr/REHBER.md#arch-linux-aur),
[Snap](docs/tr/REHBER.md#snap), [pipx / pip](docs/tr/REHBER.md#pipx--pip).

**Kaynaktan** (her işletim sistemi ve işlemci, çevrimdışı; pip'li Python 3.10+):
```bash
git clone https://github.com/haliskilic/ser2netweb.git && cd ser2netweb
python3 ser2netweb.py            # ya da: ./start.sh; Windows'ta: start.bat
```

## ▶️ Hızlı başlangıç

1. **Başlatın.** İlk açılış, web arayüzünün hangi adreste ve portta dinleyeceğini konsolda
   sorar (varsayılan port 8080); bir servis `127.0.0.1:8080`'de dinler.
2. **Web arayüzünü açın** ve ilk ekranda admin parolasını belirleyin. Tarayıcı yoksa:
   `ser2netweb --set-password admin`.
3. **+ Eşleme ekle:** seri portu (`COM3`, `/dev/ttyUSB0`, …) ve baud hızını seçin, 4001 gibi
   bir TCP portu verip kaydedin. Cihaz artık `HOST:4001`'de.

Linux'ta portları açan hesabın onların grubunda olması gerekir (`dialout`; Arch'ta `uucp`).
Paketler ve servis unit'leri bunu ayarlar; kendi hesabınız için:
`sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"`, ardından oturumu kapatıp açın
([docs/LINUX-SERIAL.md](docs/LINUX-SERIAL.md)). Arayüz bir ağ adresindeyse TLS açın
(Ayarlar → Admin TLS): bkz. [Güvenlik](docs/tr/REHBER.md#güvenlik).

## 💡 Örnekler

**REST API ile eşleme** (token: Ayarlar → REST API token'ı):
```bash
TOKEN="s2n_..."
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"PLC-1","kind":"net","serial":{"port":"/dev/ttyUSB0","baudrate":9600},
       "network":{"mode":"server","bind_ip":"0.0.0.0","port":4001}}' \
  http://HOST:8080/api/v1/mappings
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/status
```

**Cihazla konuşmak:** `raw` bir eşlemeye doğrudan ya da yerel bir seri port üzerinden:
```bash
nc HOST 4001                                    # raw (telnet eşlemesi için: telnet HOST 4001)
sudo socat -d -d PTY,link=/dev/ttyV0,raw,echo=0,user="$USER",group=dialout,mode=660 TCP:HOST:4001
```

**pySerial**, baud hızını ve parity'yi istemciden alan bir `rfc2217` eşlemesiyle:
```python
import serial
ser = serial.serial_for_url("rfc2217://HOST:4001", baudrate=19200, timeout=1)
ser.write(b"hello")            # uzaktaki seri cihaza gider
ser.baudrate = 115200          # RFC2217 ile uzaktaki portta uygulanır
```
Windows'ta bir COM port (com0com + hub4com) ve fazlası: [docs/VIRTUAL-COM.md](docs/VIRTUAL-COM.md).

**Geliştirici bilgisayarından bir CAN hattı**, `ser2netweb-can` istemcisiyle (token: Ayarlar
→ Erişim token'ları; `lab-can` hattın adı):
```bash
pip install "ser2netweb-can[python-can]"
export SER2NETWEB_URL=https://lab-pc:8080 SER2NETWEB_TOKEN=s2n_...
ser2netweb-can dump lab-can --filter 7E8:7F8          # candump -L satırları
ser2netweb-can send lab-can 123#DEADBEEF
```

**python-can**, aynı istemci üzerinden:
```python
import can
bus = can.Bus(interface="ser2netweb", channel="lab-can")   # url, token: yukarıdaki değişkenler
bus.send(can.Message(arbitration_id=0x123, data=[0xDE, 0xAD, 0xBE, 0xEF], is_extended_id=False))
print(bus.recv(timeout=1))
```
Wireshark, `vcan` üzerinden can-utils, CanKing, Zephyr, adaptörü USB/IP ile ödünç verme:
[docs/CAN.md](docs/CAN.md).

## 📚 Belgeler

| Rehber | İçeriği |
|---|---|
| [docs/README.md](docs/README.md) | belge dizini (Türkçe ve İngilizce) |
| [docs/tr/REHBER.md](docs/tr/REHBER.md) ([English](docs/GUIDE.md)) | her şeyin ayrıntısı: [özellikler](docs/tr/REHBER.md#özellikler), [gereklilikler](docs/tr/REHBER.md#gereklilikler), [bütün kurulumlar](docs/tr/REHBER.md#kurulum--çalıştırma), [kullanım](docs/tr/REHBER.md#kullanım), [REST API](docs/tr/REHBER.md#rest-api), [güvenlik](docs/tr/REHBER.md#güvenlik), [servis olarak çalıştırma](docs/tr/REHBER.md#servis-olarak-çalıştırma), [1024 altı portlar](docs/tr/REHBER.md#1024-altı-portlar), [dosyalar](docs/tr/REHBER.md#yapılandırma--durum-dosyaları), [test](docs/tr/REHBER.md#test) |
| [docs/CAN.md](docs/CAN.md) | CAN hatları: gereklilikler, kurulum, paylaşımlı ve özel mod, istemci tarifleri, sorun giderme |
| [docs/DOCKER.md](docs/DOCKER.md) | Docker ve compose: cihazlar, portlar, volume'lar, yükseltme |
| [docs/WINDOWS.md](docs/WINDOWS.md) | Windows servisi, güvenlik duvarı, paket yöneticileri, SmartScreen |
| [docs/PACKAGES.md](docs/PACKAGES.md) | APT, DNF ve zypper depoları |
| [docs/LINUX-SERIAL.md](docs/LINUX-SERIAL.md) | Linux seri portları: gruplar, udev kuralları, kalıcı adlar, Raspberry Pi UART'ları |
| [docs/MODBUS-MQTT.md](docs/MODBUS-MQTT.md) | MQTT topic'leri, Modbus noktaları ve Sparkplug B, tablolar halinde |
| [docs/SSO.md](docs/SSO.md) | LDAP / Active Directory ve OIDC ile giriş |
| [docs/REVERSE-PROXY.md](docs/REVERSE-PROXY.md) | arayüzün önünde nginx, Apache, Caddy, Traefik ve IIS |
| [docs/MIGRATING-FROM-SER2NET.md](docs/MIGRATING-FROM-SER2NET.md) | klasik ser2net'ten geçiş |
| [docs/VIRTUAL-COM.md](docs/VIRTUAL-COM.md) | istemcide sanal COM / tty portlar |
| [docs/PRIVACY.md](docs/PRIVACY.md) | neyin nerede ve ne kadar tutulduğu |
| [docs/maintainers/SIGNING.md](docs/maintainers/SIGNING.md) | Windows exe'sinin kod imzalaması |
| [docs/maintainers/PACKAGING.md](docs/maintainers/PACKAGING.md) | bir Linux ya da BSD dağıtımı için paketleme |

`docs/` altındaki konu rehberleri İngilizcedir. Değişiklikler: [CHANGELOG.md](CHANGELOG.md) ·
katkı: [CONTRIBUTING.md](CONTRIBUTING.md).

## ⌨️ Komut satırı seçenekleri

`ser2netweb [seçenekler]`, `python3 ser2netweb.py [seçenekler]` ya da
`ser2netweb-windows-x64.exe [seçenekler]`; `--help` hepsini listeler:

| Seçenek | Ne yapar |
|---|---|
| `--data-dir KLASÖR` | `config.json`, yedekler, log'lar ve trace'lerin yeri ([her kurulumun varsayılanı](docs/tr/REHBER.md#komut-satırı-seçenekleri)) |
| `--config DOSYA` | başka bir yerdeki `config.json`; veri klasörü o zaman onun klasörüdür |
| `--reconfigure` | web arayüzünün adresini ve portunu yeniden sorar, sonra başlar |
| `--online`, `--no-bootstrap` | kaynak kurulum: bağımlılık kurulumu PyPI'ye başvurabilir ya da atlanır |
| `--version`, `--about`, `--licenses` | sürüm; bileşenler ve her birinin nereden yüklendiği; lisans metinleri |
| `--healthcheck` | bu veri klasörünün çalışan kopyası `/healthz`'e yanıt veriyorsa 0 ile çıkar |
| `--set-password KULLANICI` | yerel bir hesabın parolasını belirler (yoksa admin olarak açar), oturumlarını ve iki adımlı girişini kapatır |
| `--sign-out-all` | web arayüzündeki bütün oturumları kapatır |
| `--reload` | çalışan kopyanın `config.json`'u yeniden uygulamasını sağlar |
| `--check-update` | yeni bir sürüm olup olmadığına hemen bakar ve bu kurulumun nasıl güncelleneceğini söyler (çıkış 0: güncel, 2: daha yenisi var) |
| `--make-update-mirror DIR`, `--version X` | en son sürümü (ya da X'i) GitHub'dan kontrol ederek bir klasöre doldurur; düğümler oradan güncellenir |
| `--update`, `--version X`, `--from DIR`, `--yes` | bu kurulum kendini güncelleyebiliyorsa (Windows exe'si ve servisi, Linux ikili dosyası, pip) daha yeni sürümü indirir, doğrular ve kurar; `--from DIR`: bir klasörden, `--yes`: sormadan |
| `--install-service`, `--uninstall-service`, `--service-name AD`, `--allow-unsafe-location` | Windows servisi ([docs/WINDOWS.md](docs/WINDOWS.md)) |

Ortam değişkenleri (`SER2NETWEB_BIND_IP`, `SER2NETWEB_PORT`, …):
[rehber](docs/tr/REHBER.md#ortam-değişkenleri).

## 📜 Lisans

ser2netweb **çift lisanslıdır**: [GNU AGPL-3.0](LICENSE) ya da AGPL-3.0 yükümlülükleri
olmadan kapalı kaynak ürün, cihaz veya SaaS için **ticari lisans**
([COMMERCIAL_LICENSE.md](COMMERCIAL_LICENSE.md), **mail@haliskilic.com.tr**). CAN istemcisi
`ser2netweb-can` MIT lisanslıdır. Birlikte gelen bileşenler kendi lisanslarını korur
([THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)); değiştirilmiş bir sürümün kaynak kodu
bağlantısı ve gerisi: [rehber](docs/tr/REHBER.md#lisans). Güvenlik açığı bildirimi:
[SECURITY.md](SECURITY.md). Katkılar memnuniyetle karşılanır (tek seferlik bir
[Katkıcı Lisans Sözleşmesi](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823) ile).

Telif © 2026 Halis KILIÇ.

## ❤️ Projeyi destekle

ser2netweb işine yarıyorsa **[GitHub Sponsors üzerinden destek olmayı ❤️](https://github.com/sponsors/haliskilic)** düşünebilirsin — sponsorluklar test donanımını ve projenin bakımına ayrılan zamanı karşılıyor.
GitHub hesabın yoksa **[bir kahve ısmarlayabilirsin ☕](https://buymeacoffee.com/haliskilic)**.

Yol haritası: [`ROADMAP.md`](ROADMAP.md) · English: [`README.en.md`](README.en.md)
