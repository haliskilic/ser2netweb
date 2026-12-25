---
title: "Windows, Linux, macOS ve Docker'a kurulum"
description: "ser2netweb'i kurmanın her yolu: standalone binary, winget, Scoop, Chocolatey, .deb/.rpm, APT ve DNF depoları, pipx, Homebrew, AUR, Snap, Docker, kaynak."
---

**🌐 [Türkçe](install.md) · [English](../../user-guide/install.md)**

# Kurulum & Çalıştırma

Aşağıdaki tablodan bir yol seçin, ser2netweb'i kurun ve başlatın; gereklilikler ve her yolun ayrıntıları ardından gelir. [Komut satırı seçenekleri](command-line.md) ve [servis olarak çalıştırma](service.md) ayrı sayfalardadır.

| Yol | Nerede çalışır | Ne gerekir |
|---|---|---|
| [Standalone binary](#standalone-binary-başka-hiçbir-şey-kurmak-gerekmez) | Windows x64; glibc ≥ 2.28 olan Linux x86_64 ve arm64 (64-bit işletim sistemli Raspberry Pi 3/4/5) | hiçbir şey |
| [winget](#windows-paket-yöneticileri-winget-scoop-chocolatey) (`winget install haliskilic.ser2netweb`) | Windows 10/11, Windows Server 2016 ya da daha yenisi (x64) | winget; veri `%LOCALAPPDATA%\ser2netweb`'de |
| [Scoop](#windows-paket-yöneticileri-winget-scoop-chocolatey) (`haliskilic/scoop-bucket` bucket'ı) | Windows 10/11, Windows Server 2016 ya da daha yenisi (x64) | Scoop; veri `~\scoop\persist\ser2netweb\data`'da |
| [Chocolatey](#windows-paket-yöneticileri-winget-scoop-chocolatey) (`choco install ser2netweb`) | Windows 10/11, Windows Server 2016 ya da daha yenisi (x64) | Chocolatey; veri `%LOCALAPPDATA%\ser2netweb`'de |
| [`.deb` / `.rpm` paketi](#linux-paketleri-deb--rpm) (apt / dnf) | Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS; Fedora, RHEL / AlmaLinux / Rocky 8+ (x86_64, arm64) | hiçbir şey; veri `/var/lib/ser2netweb`'te |
| [APT deposu](#paket-depoları-apt-dnf-zypper) | Debian 11+, Ubuntu 20.04+, 64-bit Raspberry Pi OS (amd64, arm64) | hiçbir şey; güncellemeler `apt upgrade` ile gelir |
| [DNF / YUM deposu](#paket-depoları-apt-dnf-zypper) (zypper da) | Fedora, RHEL / AlmaLinux / Rocky 8+, openSUSE Leap 15.6+ (x86_64, aarch64) | hiçbir şey; güncellemeler `dnf upgrade` / `zypper update` ile gelir |
| [Docker](#docker) (GHCR, Docker Hub) | Linux host'lar: amd64, arm64, arm/v7 (32-bit Raspberry Pi OS) | Docker |
| [pipx / pip](#pipx--pip) (PyPI) | her işletim sistemi ve işlemci | Python 3.10+, pipx; veri kullanıcının veri klasöründe |
| [Homebrew](#homebrew-macos-linux) (`brew install haliskilic/tap/ser2netweb`) | macOS (Apple silicon, Intel), Linux | Homebrew; veri `$(brew --prefix)/var/ser2netweb`'te |
| [AUR](#arch-linux-aur) (`ser2netweb-bin`) | Arch Linux, Manjaro, EndeavourOS (x86_64, aarch64) | bir AUR yardımcısı ya da `makepkg`; veri `/var/lib/ser2netweb`'te |
| [Snap](#snap) (`snap install ser2netweb`) | snapd olan Linux (amd64, arm64): yalnızca USB seri adaptörler | snapd; veri `/var/snap/ser2netweb/common/data`'da |
| Kaynaktan (aşağıda) | her işletim sistemi ve işlemci: macOS, 32-bit ARM, ARM üzerinde Windows da | pip'li Python 3.10+; paketlenmiş wheel'lerle offline |

```bash
# Linux / macOS / Raspberry Pi (her işlemci)
python3 ser2netweb.py            # veya: ./start.sh

# Windows
start.bat
```

## Gereklilikler

- **Python 3.10+** (sistemde kurulu) ve pip (Debian / Ubuntu / Raspberry Pi OS'ta ayrı
  paket: `sudo apt install python3-pip`). Başka hiçbir şey gerekmez — bağımlılıklar
  `vendor/wheels/` içinde gelir ve ilk çalıştırmada `./lib`'e kurulur (offline), her işletim
  sisteminde ve işlemcide. Daha eski bir `python3` (RHEL / AlmaLinux / Rocky 8 ve 9) bir
  mesajla reddedilir: daha yenisini kurun (`sudo dnf install python3.11`; `./start.sh` onu
  bulur) ya da standalone binary'yi kullanın.
  CI 3.10–3.15'i dener; ömrünü doldurmuş bir Python (3.10), onun için sabitlenmiş bir
  bağımlılıkta onu destekleyen hiçbir sürümün düzeltmediği bilinen bir açık çıkana kadar
  desteklenir ve bırakılması bir ara sürüm önceden duyurulur
  ([CONTRIBUTING → Python sürümleri](../../../CONTRIBUTING.md#python-sürümleri)).
- Linux'ta seri portu **açmak** için kullanıcının seri cihazların grubunda olması gerekir
  (port **listelemek** için ayrıcalık gerekmez). Bu grup Debian, Ubuntu, Raspberry Pi OS,
  Fedora, RHEL ve openSUSE'de `dialout`, Arch, Manjaro ve EndeavourOS'ta ise `uucp`'dir (bu
  dağıtımlarda `dialout` grubu yoktur); hangisi olduğunu cihaz söyler:
  `stat -L -c %G /dev/ttyUSB0`.
  ```bash
  sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"   # ardından oturumu kapatıp aç
  ```
  Açılmayan bir port, kaybolan bir cihaz, Raspberry Pi UART'ı:
  [`docs/tr/LINUX-SERIAL.md`](../LINUX-SERIAL.md).
- Windows'ta COM portları için ek yetki gerekmez.
- (Opsiyonel) self-signed yönetim sertifikası üretmek için `cryptography`
  (`requirements/optional.txt`); yoksa varsa `openssl` komutu kullanılır.

## Standalone binary (başka hiçbir şey kurmak gerekmez)

Her sürümde Windows `.exe` ve Linux binary'si **GitHub Releases**'a eklenir. İkisi de
her şeyi içinde taşıyan tek bir dosyadır: Python, OpenSSL, VC++ runtime (Windows),
MQTT / LDAP / OIDC desteği. Python, `openssl` ya da başka bir paket gerekmez. İndir,
çalıştır; config/log `data/` altında binary'nin yanına yazılır.

| Dosya | Çalıştığı sistemler |
|---|---|
| `ser2netweb-windows-x64.exe` | Windows 10/11, Windows Server 2016 ve sonrası (x64) |
| `ser2netweb-linux-x64` | glibc ≥ 2.28 olan x86_64 Linux: RHEL / AlmaLinux / Rocky 8+, Debian 11+, Ubuntu 20.04+, Fedora, openSUSE Leap 15 (musl/Alpine değil — orada Docker kullanın) |
| `ser2netweb-linux-arm64` | glibc ≥ 2.28 olan 64-bit ARM Linux: Raspberry Pi 3/4/5 (64-bit Raspberry Pi OS 11+ veya Ubuntu), ARM endüstriyel gateway'ler, AWS Graviton, aynı dağıtımlar |

2.9.x'e kadar bu dosyaların adı `ser2net-*` idi (`ser2net-linux-x64`, …); 3.0.0'dan itibaren
bir sürümde yalnızca `ser2netweb-*` adlarıyla bulunurlar. Eski adları kullanan bir indirme
script'inin yeni adlara geçmesi gerekir.

Diğer platformlar — 32-bit ARM (32-bit Raspberry Pi OS, armv7 gateway'ler), macOS, ARM
üzerinde Windows: kaynaktan çalıştırın (`python3 ser2netweb.py`); orada da offline çalışır (bkz.
*Offline kurulum*). 32-bit ARM'da Docker imajı (arm/v7) da kullanılabilir. ARM üzerindeki Windows 11 x64 exe'yi de (emülasyonla) çalıştırır.

Her sürümde ayrıca `SHA256SUMS`, her binary için CycloneDX SBOM (`*.cdx.json`), lisans
metinleri, Linux binary'leri için systemd unit'i `ser2netweb-standalone.service`, bir binary'yi
onunla kuran `ser2netweb-install.sh` (bkz. [*Servis olarak çalıştırma*](service.md)), Linux binary'lerinin
`.deb` / `.rpm` paketleri (bkz. *Linux paketleri*), PyPI paketinin wheel ve sdist dosyaları ve
güncelleme kontrolünün okuduğu `update-manifest.json` (bkz. [*Güncellemeler*](updates.md)) yayımlanır;
binary'ler, paketler ve manifesto GitHub'ın derleme kaynağı imzasıyla (build provenance)
doğrulanabilir: `sha256sum -c SHA256SUMS --ignore-missing`,
`gh attestation verify ser2netweb-linux-x64 -R haliskilic/ser2netweb`. Windows exe'si **henüz
imzalanmıyor** (bir imzalama servisi tanımlanınca imzalanacak —
[`docs/tr/maintainers/SIGNING.md`](../maintainers/SIGNING.md)); bu yüzden ilk çalıştırmada SmartScreen uyarabilir.
Windows'ta `Get-FileHash` ile `SHA256SUMS`'a karşı ve `gh attestation verify` ile
doğrulayın, sonra *Ek bilgi → Yine de çalıştır* ([`docs/tr/WINDOWS.md`](../WINDOWS.md)).

Bu, her PR'da ve her sürümde test edilir (`tests/packaging/test_standalone.py`):
- paketin içindekiler işletim sisteminin temel kütüphanelerinden (glibc ≤ 2.28 / Windows
  sistem DLL'leri) başka bir şeye ihtiyaç duymamalı (Linux'ta x86_64 ve arm64);
- binary boş bir `PATH` ile (Python yok, `openssl` yok) çalışmalı;
- Linux binary'si temiz AlmaLinux 8/9, Debian 11/12, Ubuntu 20.04/22.04/24.04/26.04,
  openSUSE Leap 15.6 ve Fedora konteynerlerinde çalışmalı; termios sabiti olmayan bir hızda
  (250000 baud) bir seri port da açabilmeli.

Linux notları:
- `chmod +x ser2netweb-linux-x64`; seri portlar cihazların grubunu gerektirir (`dialout`;
  Arch'ta `uucp`, bkz. Gereklilikler).
- Binary açılışta kendini `$TMPDIR`'e (varsayılan `/tmp`) açar. `/tmp` `noexec` ile
  bağlıysa `TMPDIR`'i öyle olmayan bir klasöre yönlendirin (`ser2netweb-install.sh` bunu servis
  için yapar). Çalıştığı sürece bu kopyayı
  kilitli tutar ve erişim zamanlarını tazeler; böylece systemd-tmpfiles, tmpreaper gibi
  geçici dosya temizleyicileri uzun süre çalışan bir binary'nin dosyalarını silmez.
  Öldürülen bir sürecin geride bıraktığı kopya ise her zamanki gibi temizlenir.
- Sertifika kontrolleri (TLS üzerinden MQTT, OIDC, LDAPS / StartTLS, HTTPS webhook'lar,
  TLS'li SMTP) için dağıtımın CA paketini, ayarlıysa `SSL_CERT_FILE` / `SSL_CERT_DIR`'i
  kullanır (MQTT eşlemesi ya da LDAP için bir CA dosyası verilmemişse).

`ser2netweb --about` sürümleri (Python, OpenSSL, bileşenler) ve her bileşenin nereden
yüklendiğini gösterir; bilinen klasörler kısaltılır (`<python>`, `<ser2netweb>`, `<bundle>`,
`<override>`, `~`), böylece yoldaki hesap adı görünmez. Hata bildirirken ekleyin;
yapıştırdığınız log satırlarındaki IP adreslerini, kullanıcı adlarını ve host adını
maskeleyin. `ser2netweb --licenses` binary'nin içindeki her bileşenin lisans metnini yazar
(sürümlere `*.THIRD-PARTY-LICENSES.txt` olarak da eklenir).

Kendin derlemek için:
- Windows: `pwsh tools\build\build_standalone_windows.ps1` (sürümlerde çalışan derleme: sabitlenmiş
  python-build-standalone yorumlayıcısı, hash kilitli paketler, lisans metinleri ve SBOM) ya
  da kendi Python 3.12'nizle
  `pip install --require-hashes --only-binary=:all: -r requirements/lock.txt -r requirements/build.txt && pyinstaller packaging/pyinstaller/ser2netweb.spec`
  (spec, `--licenses` metnini o ortamdan kendisi yazar)
- Linux (eski dağıtımlarda da çalışsın diye eski glibc'li bir konteynerde):
  `docker run --rm -v "$PWD:/src" -w /src almalinux:8 bash tools/build/build_standalone_linux.sh`

İlk çalıştırmada:
1. **Konsolda** arayüzün hangi IP'den erişileceği sorulur (makine IP'leri; IPv4, IPv6 ya
   da ikisi için tüm arayüzler; veya custom) ve port (varsayılan 8080). Enter mevcut adresi
   korur: ilk çalıştırmada bu, başsız/servis ortamının da varsayılanı olan güvenli
   **127.0.0.1**'dir.
2. Tarayıcıda açılan adrese gidin; **ilk ekranda admin parolasını belirleyin**. Sayfayı
   makinenin IP adresiyle ya da `localhost` ile açın: başka bir host adıyla (reverse proxy,
   Docker host'unun adı) gelindiğinde kurulum sayfası ayrıca `data/setup-code.txt`
   içindeki tek kullanımlık kodu ister; böylece başka bir web sayfası yeni bir kurulumu ele
   geçiremez (DNS rebinding). Tarayıcı yoksa: `ser2netweb --set-password admin` (bkz. [Güvenlik](security.md)).
3. Panodan **Eşleme ekle** ile COM/tty seçip IP:port'a eşleyin.

Bind IP'yi sonradan değiştirmek:
```bash
python3 ser2netweb.py --reconfigure
```

## Windows paket yöneticileri (winget, Scoop, Chocolatey)

Her sürümün aynı `ser2netweb-windows-x64.exe`'si (SHA-256'sı doğrulanarak); paket yöneticisi
onu `PATH`'e `ser2netweb` olarak koyar ve güncel tutar:
```powershell
winget install haliskilic.ser2netweb        # sonra: winget upgrade haliskilic.ser2netweb
scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket
scoop install haliskilic/ser2netweb         # sonra: scoop update ser2netweb
choco install ser2netweb                    # (yönetici olarak) sonra: choco upgrade ser2netweb
```
Programın klasörü paket yöneticisinindir; bu yüzden ser2netweb verisini oraya koymaz
(`ser2netweb --about` paket yöneticisinin adını, `ser2netweb --help` veri klasörünü gösterir;
`--data-dir` başka bir klasör seçer):

| | Veri (`config.json`, yedekler, log'lar) |
|---|---|
| winget | `%LOCALAPPDATA%\ser2netweb` (3.0.0: winget'in paket klasöründeki `data\`; yükseltmeler onu korur, sonraki sürümler de onu kullanmaya devam eder) |
| Scoop | `~\scoop\persist\ser2netweb\data`, Scoop'un güncellemelerde koruduğu klasör (`scoop uninstall --purge ser2netweb` siler) |
| Chocolatey | `%LOCALAPPDATA%\ser2netweb` (Chocolatey'nin klasörünü tanıyan ilk sürümden itibaren; 3.0.0 oraya gönderilmez) |

Servis olarak: yönetici olarak açılmış bir komut isteminde `ser2netweb --install-service`,
indirilen exe'de olduğu gibi exe'yi `C:\Program Files\ser2netweb\`'e kopyalar (veri
`C:\ProgramData\ser2netweb\`'de); paket yöneticisinin yükseltmeleri bu yüzden servise
ulaşmaz: her yükseltmeden sonra `ser2netweb --install-service`'i yeniden çalıştırın, paketi
kaldırmadan önce de `ser2netweb --uninstall-service`'i
([`docs/tr/WINDOWS.md`](../WINDOWS.md#winget-scoop-ve-chocolatey)).

## Linux paketleri (.deb / .rpm)

Her sürümde Linux binary'si x86_64 ve arm64 için paket olarak da bulunur:
`ser2netweb_X.Y.Z_amd64.deb` / `ser2netweb_X.Y.Z_arm64.deb` (Debian 11+, Ubuntu 20.04+, 64-bit
Raspberry Pi OS) ve `ser2netweb-X.Y.Z-1.x86_64.rpm` / `ser2netweb-X.Y.Z-1.aarch64.rpm` (Fedora,
RHEL / AlmaLinux / Rocky 8+); X.Y.Z sürümün numarasıdır. İndirin (denetlemek için
`SHA256SUMS`'u da), sonra:
```bash
sudo apt install ./ser2netweb_X.Y.Z_amd64.deb      # Debian, Ubuntu, Raspberry Pi OS
sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm   # Fedora, RHEL, AlmaLinux, Rocky
sudo systemctl enable --now ser2netweb             # kurulum servisi kendisi başlatmaz
```
Binary'yi `/usr/bin/ser2netweb`, unit'ini `/usr/lib/systemd/system/ser2netweb.service`
(`ser2netweb-standalone.service`'in bu yolla hali: aynı sandbox), `ser2netweb` hesabını ve veri
dizini `/var/lib/ser2netweb`'i (0700), lisans metinlerini ve belgeleri de (bu rehber, kullanım
örnekleri ve konu rehberleri; Türkçe ve İngilizce) `/usr/share/doc/ser2netweb` altına,
sayfalar arası bağlantılar internetsiz de çalışsın diye `docs/`'taki düzenle kurar: İngilizceleri en üstte ve
`user-guide/`, `use-cases/`, `maintainers/` altında, Türkçeleri `tr/` altında (ekran
görüntüleri olmadan). Kurulum servisi ne
etkinleştirir ne başlatır; bunu
`sudo systemctl enable --now ser2netweb` yapar, web arayüzü de o zaman `127.0.0.1:8080`'de
dinler (ağ için: `sudo systemctl edit ser2netweb`, bkz. [*Servis olarak çalıştırma*](service.md)).
`/etc/ser2netweb/helper.json`'un adını verdiği CAN arayüzlerinin bit hızını ve modlarını
ayarlayan isteğe bağlı root yardımcısı `ser2netweb-helper.service`'i de kurar; o da kapalıdır
(`sudo systemctl enable --now ser2netweb-helper`; o dosyanın ve systemd-networkd'nin CAN
ayarlarının örnekleri `/usr/share/doc/ser2netweb/examples`'tadır).
`--data-dir` verilmezse paketteki `ser2netweb` bu veri dizinini kullanır:
`sudo -u ser2netweb ser2netweb --set-password admin` ilk parolayı belirler. Daha yeni bir
paket (dosyasıyla `apt install` / `dnf install`) çalışan servisi yeniden başlatır; paketi
kaldırmak (`sudo apt remove ser2netweb`, `sudo dnf remove ser2netweb`) servisi durdurup
devre dışı bırakır, `/var/lib/ser2netweb`'i ve hesabı bırakır (onları elle silin). Klasik
ser2net daemon'unun `ser2net` paketiyle ilgisi yoktur: ikisi birlikte kurulabilir.
`/tmp`'nin `noexec` ile bağlı olduğu yerde paket, iki servisin de binary'yi `/tmp` yerine
`/var/cache/ser2netweb` ve `/var/cache/ser2netweb-helper` altına açmasını sağlar (paket
kaldırılınca silinen bir drop-in, `tmpdir.conf`). `/tmp` sonradan `noexec` yapıldıysa aynı
paketi yeniden kurun (`apt install --reinstall`, `dnf reinstall`).
Elle çalıştırılan bir komuta da böyle bir klasör gerekir; servis onu oluşturduktan sonra:
`sudo -u ser2netweb env TMPDIR=/var/cache/ser2netweb ser2netweb --set-password admin`.
`gh attestation verify ser2netweb_X.Y.Z_amd64.deb -R haliskilic/ser2netweb` nerede
derlendiğini denetler. Paket 2.9.x kurulumunu (`ser2net.service`, `/var/lib/ser2net`) taşımaz;
bunu `ser2netweb-install.sh` yapar (*Servis olarak çalıştırma* altında [*2.9.x'ten
yükseltme*](service.md#29xten-yükseltme)). `ser2netweb-install.sh` ile kurulmuş bir binary'nin unit'i
`/etc/systemd/system`'dedir ve paketinkini gizler: önce
`sudo sh ser2netweb-install.sh --uninstall` (veri kalır), sonra paket.

## Paket depoları (apt, dnf, zypper)

Aynı paketler GitHub Pages'teki imzalı depolardan da gelir
([depoların sayfası](https://haliskilic.github.io/ser2netweb/packages/)); böylece paket yöneticisi onları güncel tutar (en
yeni üç sürüm, x86_64 ve arm64; güncelleme, kaldırma ve nasıl denetlendikleri
[docs/tr/PACKAGES.md](../PACKAGES.md)'de):
```bash
# Debian, Ubuntu, Raspberry Pi OS (64-bit)
sudo curl -fsSLo /usr/share/keyrings/ser2netweb-archive-keyring.gpg https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.gpg
sudo curl -fsSLo /etc/apt/sources.list.d/ser2netweb.sources https://haliskilic.github.io/ser2netweb/ser2netweb.sources
sudo apt update
sudo apt install ser2netweb
# Fedora, RHEL, AlmaLinux, Rocky
sudo curl -fsSLo /etc/yum.repos.d/ser2netweb.repo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo dnf install ser2netweb
# openSUSE
sudo rpm --import https://haliskilic.github.io/ser2netweb/ser2netweb-archive-keyring.asc
sudo zypper addrepo https://haliskilic.github.io/ser2netweb/ser2netweb.repo
sudo zypper refresh
sudo zypper install ser2netweb
sudo systemctl enable --now ser2netweb             # kurulum servisi kendisi başlatmaz
```
Depolar `B587 60E7 C0B0 515E 81D2  50F9 8164 D694 711B B799` anahtarıyla imzalıdır
(RSA 4096, 2031-11-12'ye kadar; sitede `ser2netweb-archive-keyring.asc` / `.gpg`, depoda
[`packaging/linux/ser2netweb-archive-keyring.asc`](../../../packaging/linux/ser2netweb-archive-keyring.asc)):
dnf ilk kurulumda onu gösterir, yalnızca bu parmak iziyle onaylayın. Depodaki `.rpm`
dosyaları da bu anahtarla imzalıdır; dnf ve zypper ikisini de denetler: her paketin
SHA-256'sını taşıyan depo meta verisini ve her paketin kendi imzasını (`repo_gpgcheck=1`;
dnf için `gpgcheck=1`, zypper için `pkg_gpgcheck=1`: zypper bu olmadan, meta verinin imzası
geçerliyse paketin imzasına bakmaz). Paketler imzalanmaya başlamadan önce indirilmiş bir
`ser2netweb.repo` `gpgcheck=0` der ve çalışmaya devam eder (meta veri yine denetlenir);
dosyayı yeniden indirmek (zypper'da depoyu kaldırıp yeniden eklemek) paket denetimini de
açar.
GitHub'daki sürümün `.rpm` dosyaları aynı paketlerin imzasız derlemesidir (`SHA256SUMS`,
`gh attestation verify`); ayrıntılar [docs/tr/PACKAGES.md](../PACKAGES.md)'de.

## pipx / pip

PyPI paketi `ser2netweb`, Python 3.10 ya da daha yenisinin olduğu her işletim sistemi ve
işlemci için:
```bash
pipx install ser2netweb             # ya da "ser2netweb[all]": MQTT, LDAP, OIDC, sertifikalar da
ser2netweb                          # ilk çalıştırma web arayüzünün adresini sorar
pipx upgrade ser2netweb
```
pip bağımlılıkları PyPI'den kurar (`requirements.txt`'teki sürümlerin çevresinde aralıklar),
bu yüzden ağ ya da bir paket deposu aynası gerekir; `vendor/wheels` altındaki wheel'ler kaynak
kurulum içindir. `mqtt` (paho-mqtt), `ldap` (ldap3), `oidc` (authlib), `tls` (cryptography:
süreç içinde kendinden imzalı sertifika), `can` (python-can: Linux sürücüsü olmayan CAN
adaptörleri), `dbc` (cantools: ARXML, KCD ve SYM veritabanları; DBC dosyaları için
gerekmez), trafik geçmişinin SFTP ve Windows ya da Samba paylaşımı üzerindeki
[arşiv hedefleri](archives.md) için `sftp` (asyncssh) ile `smb` (smbprotocol) ve `all` ekleri isteğe bağlı
paketleri ekler (sonradan:
`pipx inject ser2netweb paho-mqtt`). pip / pipx kurulumu verisini paketin yanında değil,
kullanıcının veri klasöründe tutar:

| İşletim sistemi | Veri klasörü |
|---|---|
| Linux ve diğer Unix'ler | `$XDG_DATA_HOME/ser2netweb`, yoksa `~/.local/share/ser2netweb` |
| macOS | `~/Library/Application Support/ser2netweb` |
| Windows | `%LOCALAPPDATA%\ser2netweb` |

`--data-dir` (ya da `--config`) başka bir klasör seçer; `ser2netweb --help` bu klasörü
gösterir, `ser2netweb --about` da `Build: Python package (pip / pipx)` der.
`python -m ser2netweb` de aynısını çalıştırır. Servis için binary'yi, paketleri ya da Docker'ı kullanın:
pip kurulumu Windows servisi olamaz (`--install-service` reddeder) ve kendine ait bir systemd
unit'i yoktur.

## Homebrew (macOS, Linux)

`haliskilic/tap` tap'indeki formül ser2netweb'i sürümün kaynağından, Homebrew'un Python
3.15'inin bir sanal ortamına derler; MQTT, LDAP, OIDC, SFTP (`asyncssh`), SMB (`smbprotocol`)
ve `cryptography` (Homebrew'un kendi formülünden) içindedir; `bcrypt` (SFTP için parolalı
OpenSSH anahtarları: kaynaktan derlemek için Rust ve derleme sırasında crates.io erişimi
gerektirir) ve CAN ekleri (`python-can`, `cantools`) dışarıda bırakılır (parolalar, şifresiz
OpenSSH anahtarları ve PEM/PKCS#8 anahtarları SFTP'de çalışır):
```bash
brew trust haliskilic/tap                 # bir kez: Homebrew başka bir tap'in formüllerini ancak güvenilince yükler
brew install haliskilic/tap/ser2netweb
brew services start ser2netweb            # web arayüzü 127.0.0.1:8080'de, yeniden başlatmadan sonra da
ser2netweb --data-dir "$(brew --prefix)/var/ser2netweb" --set-password admin
```
Servis sizin hesabınızla çalışır (macOS'ta bir launchd agent'ı, Linux'ta bir systemd kullanıcı
unit'i); verisi, `all.log` da, `$(brew --prefix)/var/ser2netweb`'tedir; `brew services info
ser2netweb` durumunu gösterir. `brew upgrade ser2netweb`'ten sonra: `brew services restart
ser2netweb`; `brew uninstall ser2netweb` veri klasörünü bırakır. Yukarıdaki gibi `--data-dir`
her sürümde çalışır; 3.0.0'dan sonraki sürümlerde Homebrew kurulumunun varsayılanı da bu
klasördür ve `ser2netweb --about` `Build: Homebrew formula` der. 3.0.0, `--data-dir`
verilmeden çalıştırıldığında verisini (pip kurulumu gibi) kullanıcının veri klasöründe
tutuyordu: o klasörde bir `config.json` varken `$(brew --prefix)/var/ser2netweb`'te yoksa
sonraki sürümler orayı kullanmayı sürdürür. Seri portlar: macOS'ta
`/dev/cu.usbserial-*` / `/dev/cu.usbmodem*`; Linux'ta hesabınızın portların grubunda olması
gerekir (`dialout`, Arch'ta `uucp`). Tap her yeni sürümün formülünü bir gün içinde önerir
(oradaki "bump" iş akışı); formülü `packaging/homebrew/make_formula.py` üretir.

## Arch Linux (AUR)

AUR paketi `ser2netweb-bin`, sürümün x86_64 ve aarch64 binary'sidir ve `.deb`'in kurduğu gibi
kurulur:
```bash
yay -S ser2netweb-bin                     # ya da paru, ya da elle:
# git clone https://aur.archlinux.org/ser2netweb-bin.git && cd ser2netweb-bin && makepkg -si
sudo systemctl enable --now ser2netweb    # kurmak servisi başlatmaz
sudo -u ser2netweb ser2netweb --set-password admin
```
`/usr/bin/ser2netweb`'i, `/usr/lib/systemd/system/ser2netweb.service` unit'ini (bu yol ve
Arch'ın seri port grubu `SupplementaryGroups=uucp` ile `ser2netweb-standalone.service`), `ser2netweb`
hesabını ve `/var/lib/ser2netweb`'i (`.deb`'deki gibi sysusers.d / tmpfiles.d) ve lisans
metinlerini `/usr/share/licenses/ser2netweb-bin` altına kurar. Güncelleme çalışan servisi
yeniden başlatmaz (`sudo systemctl try-restart ser2netweb`); paketi kaldırmak veriyi ve hesabı
bırakır. Klasik daemon'un `ser2net` paketiyle ilgisi yoktur: ikisi birlikte kurulabilir. Her
sürüm onu günceller (`.github/workflows/aur.yml`, önce bir Arch container'ında derleyip kurar);
`PKGBUILD`'i `packaging/aur/make_pkgbuild.py` üretir.

## Snap

`ser2netweb` snap'i (strict confinement; amd64, arm64) sürümün binary'sidir; servisi siz
açana kadar kapalıdır:
```bash
sudo snap install ser2netweb
sudo snap connect ser2netweb:raw-usb            # USB seri adaptörler (kendiliğinden bağlanmaz)
sudo snap connect ser2netweb:hardware-observe   # port listesinin ayrıntıları (isteğe bağlı)
sudo snap connect ser2netweb:can-bus            # CAN hatları: SocketCAN adaptörleri (can0 ...)
sudo snap start --enable ser2netweb.daemon      # web arayüzü 127.0.0.1:8080'de
sudo ser2netweb --data-dir /var/snap/ser2netweb/common/data --set-password admin
sudo snap set ser2netweb bind-ip=0.0.0.0 port=8080   # web arayüzü ağda (orada TLS kullanın)
```
Strict confinement'taki bir snap seri cihazı yalnızca bir arayüz (interface) üzerinden açar.
snapd'nin her Ubuntu'da kendisinin sağladığı ve sizin elle bağladığınız `raw-usb`
`/dev/ttyUSB*` ve `/dev/ttyACM*`'e izin verir: USB seri adaptörler, `/dev/serial/by-id`
adlarıyla da. `serial-port` için bir gadget snap'inin (Ubuntu Core) ya da snapd'nin deneysel
hotplug özelliğinin sağladığı bir slot gerekir. Dahili UART'lara (`/dev/ttyS*`, Raspberry Pi'nin
`/dev/ttyAMA0` / `serial0`'ı) normal bir Ubuntu'da snap'ten erişilemez: onlar için `.deb`'i,
binary'yi ya da Docker'ı kullanın. SocketCAN adaptöründeki (`can0` ...) bir CAN hattı için
`can-bus` arayüzü gerekir; o da kendiliğinden bağlanmaz (`sudo snap connect
ser2netweb:can-bus`). Snap bir arayüzün bit hızını değiştiremez (root yardımcısı
`ser2netweb-helper.service` snap'te yoktur): onu host'ta systemd-networkd
(`packaging/can/80-can.network`) ya da `ip link` ile ayarlayın. Servis confinement içinde
root olarak çalışır (snap servisleri böyle çalışır); verisi
`/var/snap/ser2netweb/common/data`'dadır ve `sudo snap remove --purge ser2netweb` onu siler; log'unu `sudo snap logs ser2netweb.daemon` gösterir. Tek başına
`snap set ser2netweb port=8090`, `127.0.0.1` üzerinde o port demektir; `snap unset
ser2netweb bind-ip port` `config.json`'daki adrese döner. Classic confinement'lı (sandbox'sız)
bir snap için bakımcının isteyeceği bir Snap Store incelemesi gerekirdi; böyle bir snap yoktur.

## Offline kurulum (internetsiz makine)

Bağımlılıklar `vendor/wheels/` içinde bulunur; `ser2netweb.py` ilk açılışta bunları
`./lib`'e kurar (`pip install --no-index`). İnternet gerektirmez. Set, her işletim
sisteminde ve işlemcide Python 3.10–3.15'i kapsar: psutil dışında her şey saf Python'dur,
psutil (ağ arayüzü listesi) ise Linux x86_64 ve Windows x64 için pakette vardır. Başka
yerlerde — ARM Linux (32 ve 64-bit Raspberry Pi OS), macOS, Alpine/musl, ARM üzerinde Windows
ya da 32-bit bir Windows Python'u — ilk açılış seti psutil olmadan kurar ve bunu söyler; arayüz
listeleri o zaman Python'un standart kütüphanesinden gelir ve bir arayüzü atlayabilir
(`--about` `psutil not installed` gösterir; `python3 bootstrap.py --online`, makine için
PyPI'da wheel'i varsa ya da bir C derleyicisi kuruluysa onu ekler). CI bu offline ilk açılışı
Linux x86_64 ve arm64, Windows, macOS ve 32-bit ARM'da (armv7, emülasyonla) çalıştırır.
`requirements.txt` değişince set `python3 tools/release/refresh_wheels.py` ile yenilenir
(`tests/packaging/test_vendor_wheels.py` denetler).
Her wheel'in sha256'sı `vendor/wheels/SHA256SUMS`'ta kayıtlıdır; listedeki bir wheel farklıysa
ilk açılış o setten kurulum yapmaz (CI her wheel'i PyPI'ın yayımladığı dosyayla karşılaştırır).
Kendi eklediğiniz wheel'ler listede olmadığı için olduğu gibi kurulur.
Opsiyonel özellikleri (MQTT/LDAP/OIDC) offline kaynak kurulumunda etkinleştirmek için
wheel'lerini de indirip kurun: `python3 -m pip download -r requirements/optional.txt -d
vendor/wheels`, ardından ser2netweb'in klasöründe ve çalıştığı hesapla `python3 -m pip install
--target lib --no-index --find-links vendor/wheels -r requirements/optional.txt` (internet
varsa `--no-index --find-links vendor/wheels` olmadan; `lib/` içine, çünkü dağıtımın yönettiği
bir Python paket kabul etmez).
(Standalone binary bunları zaten içerir.)

## Kaynak kurulumu yükseltmek

Dosyaları güncelleyin (`git pull` ya da yeni kaynağı eskisinin üzerine açın) ve ser2netweb'i
yeniden başlatın. Yeni sürüm bağımlılıkları başka sürümlere sabitliyorsa ilk açılış onları
`lib/` içine kurar; çevrimdışı ve bir kez (birkaç saniye). `lib/`'e kendi eklediğiniz paketler
kalır, eski sürümlerin metadata klasörleri silinir. `lib/.ser2net-deps.json`, `lib/`'in neye
göre kurulduğunu (sabitlemeler, Python sürümü, platform) kaydeder; böylece yeni bir Python da
aynı şekilde ele alınır. 2.8.x ya da daha eski bir sürümden yükseltirken bu ilk açılış, o
sürümlerin `lib/`'de bıraktıklarını (belki de güvenlik duyurusu yayımlanmış 2.7 starlette ve
anyio'yu) değiştirir.
Bu yapılamazsa — o Python'da pip yoksa, `lib/` ser2netweb'in çalıştığı hesap için yazılabilir
değilse ya da aynı klasörden çalışan başka bir ser2netweb hâlâ açıksa — ser2netweb eski `lib/` ile
açılır ve nedenini log'una yazar (`WARNING: … ./lib …`). Güncel olmayan bir `lib/` ile de
(2.7'nin paketleri dahil) açılır ve yalnızca uyarır; bu eski paketlerin yayımlanmış güvenlik
duyuruları olduğundan yükseltmeden sonra `python3 bootstrap.py` çalıştırın.
`python3 bootstrap.py` seti elle kurar (önce ser2netweb'i durdurun ve komutu ser2netweb'in
çalıştığı hesapla çalıştırın, ör. `sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py`);
`--no-bootstrap` kullanılıyorsa her yükseltmeden sonra yol budur ve `lib/` güncel olmadıkça
açılış log'u uyarır. Çalışan bir ser2netweb'in yanında da çalışabilen tek seferlik komutlar
(`--set-password`, `--sign-out-all`, `--reload`, `--about`, `--install-service`) `lib/`'e dokunmaz,
yalnızca uyarır.

## Docker

```bash
docker compose up -d        # önce docker-compose.yml'deki `devices:` ve `ports:` kısmını düzenleyin
```
Compose olmadan [`docs/tr/DOCKER.md`](../DOCKER.md#düz-docker-run) içindeki `docker run`
komutunu kullanın (hazır imaj, `--restart unless-stopped`, `--init`, eşleme portları,
`/dev/serial/by-id` cihaz yolu, log sınırı).
Hazır imaj (her sürümde; amd64, arm64 ve 32-bit Raspberry Pi OS gibi 32-bit ARM için
arm/v7): `docker pull ghcr.io/haliskilic/ser2netweb:latest`
(ya da `:X.Y`, `:X.Y.Z`); `docker-compose.yml` bunu kullanır. 2.9.x'e kadar imaj
`ghcr.io/haliskilic/ser2net` idi: o imaj artık yok (2026-11-13'ten beri `docker pull`
başarısız olur, 2.x imajları da GHCR'da değildir); imajı `ghcr.io/haliskilic/ser2netweb`
olarak değiştirin.
2.9.x'ten kalan bir container'ı ya da compose dosyasını taşımak:
[`docs/tr/DOCKER.md`](../DOCKER.md#29xten-yükseltme). Aynı imaj, aynı digest ve etiketlerle,
Docker Hub'da da `docker.io/haliskilic/ser2netweb` olarak vardır (`docker pull
haliskilic/ser2netweb:latest`). Sürümler arasında Debian/Python
tabanı değişince `:latest` ve `:X.Y` yeni tabanla yeniden derlenir (haftalık kontrol;
`:X.Y.Z` yayımlandığı gibi kalır) — bkz. [`docs/tr/DOCKER.md`](../DOCKER.md).
Container'da arayüz `0.0.0.0`'a bağlanır (`SER2NETWEB_BIND_IP` / `SER2NETWEB_PORT` env ile
ayarlanır — başsız ortamda interaktif seçici çalışamaz; `SER2NETWEB_BIND_IP=*` IPv4 ve IPv6
tüm arayüzler demektir). Her eşlemenin portunu da yayınlayın
(yeni bir eşleme 4001 alır) ya da host ağını kullanın. Seri cihazın grubu cihazın kendisinden
alınır; olağan cihaz adlarında `--group-add` gerekmez. Süreç hiçbir zaman root olarak
çalışmaz: `ser2netweb` kullanıcısıyla (uid 10001) ya da bind mount edilen `/data` klasörünün
sahibiyle (veya verilen `--user` ile) çalışır; eski (root ile çalışan) imajların yazdığı `/data`
volume'u ilk açılışta otomatik devralınır, bind mount edilen bir klasörde eski imajın root
olarak yazdığı dosyalar klasörün sahibine verilir; yükseltmede elle bir şey yapmak gerekmez
(host ağında 1024 altında bir eşleme portu varsa `SER2NETWEB_LOW_PORTS=1` gerekir, bkz.
[`docs/tr/DOCKER.md`](../DOCKER.md#portlar-ve-ağ)).
İmajda `HEALTHCHECK` var (`ser2netweb --healthcheck`). Reverse proxy arkasında
`SER2NETWEB_PUBLIC_URL` ve `SER2NETWEB_TRUSTED_PROXIES`, Ayarlar → Reverse proxy'nin yaptığını
yapar ([`docs/tr/REVERSE-PROXY.md`](../REVERSE-PROXY.md)). Ayrıntılar:
[`docs/tr/DOCKER.md`](../DOCKER.md).

## Klasik ser2net'ten geçiş

Klasik `ser2net` servisinden (dağıtımın paketi) mi geliyorsunuz? Onun
`/etc/ser2net/ser2net.yaml` ya da `/etc/ser2net.conf` dosyasını **Ayarlar → Eşlemeleri
dışa / içe aktar** bölümünden içe aktarın: önizleme her bağlantıyı dönüşeceği eşleme olarak,
hangilerinin devre dışı geldiğini ve nedenini, neyin farklı çalıştığını gösterir. Uygulamadan
önce (uygulamak etkin eşlemeleri başlatır):
- aynı portları ve cihazları tutan klasik servisi durdurup devre dışı bırakın
  (`sudo systemctl disable --now ser2net`; onun unit'i `ser2net.service`, ser2netweb'inki
  `ser2netweb.service`: ikisi birlikte kurulu kalabilir);
- 1024 altındaki portlar için servise `CAP_NET_BIND_SERVICE` yetkisini verin ya da portları
  yukarı taşıyın (klasik servis çoğunlukla root olarak çalışırdı; Servis olarak çalıştırma
  altında [*1024 altı portlar*](service.md#1024-altı-portlar));
- TLS / istemci sertifikası satırlarını ve devre dışı gelenleri kontrol edin.

Bir eşleme seri cihazını açık tutar: açılış dizgesi (openstr) her istemci için değil, port
açıldığında bir kez gönderilir ve oturumlar arasında başka programlar cihazı kullanamaz;
klasik ser2net'in yaptığı gibi olsun isterseniz bir TCP sunucu eşlemesinde **Seri portu
yalnızca bir istemci bağlıyken aç**'ı işaretleyin. Bir UDP bağlantısının sabit uzak
adresleri (4.x `remaddr: !adres,port` ve `connback`, 3.x portlu `remaddr`) UDP hedefleri,
dosyanın ayarladığı `chardelay` (`chardelay: true`, `chardelay-scale` / `-min` / `-max`,
`sendon`; raw bağlantıda) paketleme, bir rotator da TCP bağlantıları üye olan, sırayla
dağıtan bir port havuzu olur; her biri önizlemede bir notla gösterilir.
Adımlar, farklar ve seçenek tablosu:
[`docs/tr/MIGRATING-FROM-SER2NET.md`](../MIGRATING-FROM-SER2NET.md).

---

**Sonraki:** [Komut satırı seçenekleri ve ortam değişkenleri](command-line.md) · **İlgili:** [Servis olarak çalıştırma](service.md) · [Docker](../DOCKER.md) · [Windows](../WINDOWS.md) · [Linux paket depoları](../PACKAGES.md) · [ser2net'ten geçiş](../MIGRATING-FROM-SER2NET.md)
