---
title: "Sorun giderme ve SSS: portlar, giriş, CAN, güncellemeler"
description: "ser2netweb sorunlarına kısa yanıtlar: kullanımdaki port, /dev/tty izinleri, erişilemeyen web arayüzü, unutulan parola, CAN adaptörleri, güncellemeler, günlükler."
---

**🌐 [Türkçe](troubleshooting.md) · [English](../../user-guide/troubleshooting.md)**

# Sorun giderme

En sık sorulan sorular, her biri kısa bir yanıt ve daha derine inen sayfayla. Panoda bir
eşlemenin durumunun altında yazanla başlayın: neyin ters gittiğini ve ne yapılacağını bir
cümleyle söyler; üzerine gelince açılan kutu, eşlemenin günlüğü ve `GET /api/v1/status`'taki
`last_error` ise sistemin kendi metnini tutar.

## Seri portlar ve ağ portları

### Bir eşleme portun kullanımda olduğunu söylüyor

*Port başka bir program (ya da başka bir eşleme) tarafından kullanılıyor.*: eşlemenin TCP ya da
UDP portunu başka bir şey dinliyor — başka bir program ya da başka bir veri klasörüyle çalışan
başka bir ser2netweb. Onu bulun (Linux'ta `sudo ss -lntup`, Windows'ta `netstat -ano`), sonra
eşlemeye boş bir port verin ya da o programı durdurun. 1024'ün altındaki bir port ek yetki ister
([1024 altı portlar](service.md#1024-altı-portlar)). Docker'da her eşlemenin portu ayrıca
yayımlanmalıdır ([Portlar ve ağ](../DOCKER.md#portlar-ve-ağ)).

### Seri port meşgul ya da başka bir programda

Linux'ta *Seri cihaz meşgul: başka bir program onu açmış.* (`[Errno 16] Device or resource
busy`) ya da portu başka bir programın kilitlediğini söyleyen bir not. Portu tutanlar
çoğunlukla bir `ttyACM*` üzerinde ModemManager, bir oturum açma istemi ya da çekirdek konsolu,
brltty, klasik ser2net, minicom ve picocom'dur; `sudo fuser -v /dev/ttyUSB0` portu açık tutan
programı adıyla gösterir. Panodaki *Algılanan seri portlar*, bir eşleme kullanmadan önce
çekirdek konsolu olan, oturum açma istemi çalıştıran, ModemManager'ın yoklayabileceği ya da
ser2netweb'in hesabının açamadığı bir portu işaretler
([Portu kim tutuyor](../LINUX-SERIAL.md#portu-kim-tutuyor),
[Başka programlarla paylaşılan seri portlar](usage.md#başka-programlarla-paylaşılan-seri-portlar-linux)).
Windows'ta *Seri cihazı açma izni yok* (`Access is denied`) çoğunlukla COM portunu başka bir
programın açmış olduğu anlamına gelir: onu kapatın, sonra eşlemeyi yeniden başlatın.

### /dev/ttyUSB0'da izin reddedildi

`[Errno 13] Permission denied`: ser2netweb'in çalıştığı hesap, cihazın grubunda değil; pano
grubun adını verir — Debian, Ubuntu, Raspberry Pi OS, Fedora, RHEL ve openSUSE'de `dialout`,
Arch'ta `uucp`. `stat -L -c %G /dev/ttyUSB0` onu gösterir; hesabı gruba ekleyin
(`sudo usermod -aG dialout <hesap>`) ve ser2netweb'i yeniden başlatın: çalışırken verilen bir
grup bir sonraki başlatmadan itibaren sayılır. Genel systemd unit'leri grubu
`SupplementaryGroups=dialout` ile verir (Arch, Manjaro ve EndeavourOS'ta `sudo systemctl edit
ser2netweb` ile `uucp` yapın; AUR paketinin unit'inde `uucp` zaten vardır), Docker imajı da
cihazın grubunu container'a kendiliğinden verir. Bunun için ser2netweb'i
asla root olarak çalıştırmayın ([Gruplar](../LINUX-SERIAL.md#gruplar)).

### Seri cihaz yok ya da adı değişti

*cihaz yok* durumu (`[Errno 2] No such file or directory`): adaptör çıkarılmış, henüz gelmemiş
ya da yeniden takıldıktan sonra başka bir numara almış (`ttyUSB0` → `ttyUSB1`). Kalıcı bir ad
seçin, `/dev/serial/by-id/…`, ya da eşlemenin *Seri hat* bölümünde *Adı değişirse bu cihazı USB
kimliğiyle bul*'u işaretleyin: ser2netweb adaptörü yeni adıyla bulur
([Cihaz adları](../LINUX-SERIAL.md#cihaz-adları)).

### Cihaza gönderilen her şey geri geliyor

Yazdıkların iki kez görünüyor ya da bir program her yanıtın önünde kendi isteğini alıyorsa,
iki telli RS-485 adaptörü gönderdiğini geri yolluyordur. Eşlemenin *Seri hat* bölümünde, *RS-485*
altındaki **Adaptör gönderileni geri yolluyor (yankı)** ayarını **Evet** yap. Modbus ağ geçidi
bunu kendisi fark eder ([Adaptörün yankısı](../MODBUS-MQTT.md#adaptörün-yankısı)). Yankıyı
yapan cihazın kendisiyse (giriş istemi, modem) ayara dokunma.

## Web arayüzü ve giriş

### Web arayüzüne başka bir bilgisayardan erişilemiyor

Web arayüzü varsayılan olarak yalnızca `127.0.0.1`'i dinler: konsoldaki ilk başlatma ve
Windows'un `--install-service`'i adresi sorar; bir paket, Homebrew ve snap
`127.0.0.1:8080`'de başlar. Değiştirmek için `ser2netweb --reconfigure` (yeniden sorar),
`SER2NETWEB_BIND_IP` ve `SER2NETWEB_PORT` (her başlatmada `config.json`'a üstün gelir; `*` her
arayüzdür, [Ortam değişkenleri](command-line.md#ortam-değişkenleri)), bir systemd servisi için
`sudo systemctl edit ser2netweb` ([Servis olarak çalıştırma](service.md)), snap için
`sudo snap set ser2netweb bind-ip=0.0.0.0`, Windows servisi için
`--install-service --reconfigure` ([Windows](../WINDOWS.md#yönetim-arayüzünün-adresini-değiştirme)).
Sonra:

- **Windows Güvenlik Duvarı**, bir kural izin verene kadar diğer bilgisayarları servisten
  uzak tutar; `--install-service` komutu yazdırır ([Windows Güvenlik Duvarı](../WINDOWS.md#windows-güvenlik-duvarı)).
- **Docker:** container içinde arayüz `0.0.0.0`'ı dinler; portunu yayımlayın
  (`8080:8080`) ([Portlar ve ağ](../DOCKER.md#portlar-ve-ağ)).
- *Bu makinede dinlenecek böyle bir adres yok: dinleme IP'sini kontrol et.*: adres (artık) bu
  bilgisayarın değil.
- Yönetim arayüzü TLS'i açıksa adres `https://` ile başlar.

Arayüz bir ağdan erişilebilir olmadan önce TLS'i açın ([Güvenlik](security.md)).

### Tarayıcı sertifika için uyarıyor ya da yalnızca https:// açılıyor

Self-signed bir sertifika (Ayarlar → *Yönetim arayüzü için TLS (HTTPS)* → *Self-signed
sertifika üret*), tarayıcılar ona güvenene kadar uyarı gösterir; bir CA'nın verdiği sertifika
göstermez. Süresi dolmuş ya da henüz geçerli değil görünen bir sertifika sunucunun yanlış
saatinden gelebilir ([Saat senkronizasyonu](service.md#saat-senkronizasyonu)). Bir tarayıcı
arayüzün sertifikasına bir ana makine adı altında bir kez güvendiyse, HSTS onu o ad için
`https://`'te tutar, oradaki başka düz HTTP sayfaları için de: TLS'i kapatmadan önce
*HSTS max-age*'i 0 yapın ve arayüzü bir kez açın ([Güvenlik](security.md)).

### İlk sayfa tek kullanımlık bir kod istiyor

IP adresi ya da `localhost` dışında bir ana makine adıyla (bir reverse proxy, Docker
sunucusunun adı) açılan yeni bir kurulum, başka bir web sayfası onu sahiplenemesin diye veri
klasöründeki `setup-code.txt`'teki kodu ister. Onu IP adresiyle ya da `localhost` ile açın,
kodu yazın ya da ilk parolayı sunucuda `ser2netweb --set-password admin` ile verin
([Kurulum & Çalıştırma](install.md)).

### Yönetici parolasını ya da kimlik doğrulayıcıyı kaybettim

Sunucuda `ser2netweb --set-password AD`, yerel bir hesaba yeni bir parola verir (iki kez
sorulur; henüz olmayan bir ad yönetici olur), iki adımlı girişini kapatır ve her yerdeki
oturumlarını kapatır — ser2netweb çalışırken de. Servisin `--data-dir`'i ile ve ser2netweb'in
çalıştığı hesap olarak çalıştırın: bir paket için `sudo -u ser2netweb ser2netweb
--set-password admin`, Docker'da
`docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin`.
Başka bir yönetici de Ayarlar → *Kullanıcılar*'dan yeni bir parola verebilir ya da iki adımlı
girişi kapatabilir ([Güvenlik](security.md), [Docker](../DOCKER.md#ilk-yönetici-ve-hesap-kurtarma)).

### Oturumum kapandı ya da "CSRF doğrulaması başarısız. Sayfayı yeniden yükle." görüyorum

Bir yükseltme ya da yeniden başlatma kimsenin oturumunu kapatmaz: girişler `config.json`'daki
oturum anahtarıyla imzalanır ve ikisi de onu korur. Bir oturum *Oturum süresi* dolunca
(Ayarlar → *Web arayüzü erişimi*, varsayılan 8 saat), *Herkesin oturumunu kapat* ya da
`ser2netweb --sign-out-all` ile, yeni bir parolayla ya da bir yönetici hesabın oturumlarını
kapattığında biter; sayfa bunu söyler, yeniden giriş yapınca o sayfaya dönülür. *CSRF
doğrulaması başarısız. Sayfayı yeniden yükle.* sayfanın tarayıcıdakinden eski bir CSRF
token'ı tuttuğu anlamına gelir — her giriş ve çıkış, başka bir sekmede de olsa, yenisini üretir:
sayfayı yeniden yükleyin. Bir yükseltme boyunca açık kalan pano kendini yeniden yükler. Bir
reverse proxy arkasında *Reddedildi: bu isteği başka bir web sitesinin sayfası gönderdi*,
proxy'nin tarayıcının kullandığı adresi iletmediği anlamına gelir
([Reverse proxy](../REVERSE-PROXY.md#bir-şey-çalışmadığında)).

## Yapılandırma

### Bir değişiklik yeniden başlatmadan sonra kayboldu

3.4.0'dan beri bir eşlemenin ya da CAN hattının değişikliği — web arayüzünden, REST API'den
ya da başka bir küme düğümünden — *canlıdır*: hemen çalışır, sonraki başlatma ise
`config.json`'un tuttuğu *varsayılanı* çalıştırır. Bir değişikliği *Varsayılan olarak kaydet*
ile koruyun (satırın **Diğer** menüsü ya da listelerin üstündeki şerit;
`POST /api/v1/mappings/{id}/save-default`). Satırlar canlı değişiklikleri işaretler,
kaydedilmeyenler de ser2netweb dururken günlükte adlarıyla yazılır
([Canlı ve varsayılan ayarlar](live-settings.md)).

### config.json'daki bir düzenleme etki etmiyor

ser2netweb `config.json`'u başlarken okur, sonra bellekteki kopyasıyla çalışır. Bir
düzenlemeden sonra dosyayı yeniden başlatmadan tekrar okutun: `systemctl reload ser2netweb`,
aynı `--data-dir` ile `ser2netweb --reload`, SIGHUP ya da Ayarlar → *Yapılandırma yedekleri* →
*config.json'u yeniden yükle*. Doğrulanamayan bir dosya hiçbir şeyi değiştirmez ve `all.log`
nedenini yazar. Web arayüzünde bir şey kaydetmeden önce yeniden yükleyin: bir kayıt kullanımdaki
yapılandırmayı yazar (düzenlenen dosya `backups/` içinde saklanır)
([Yapılandırma & durum dosyaları](configuration.md)).

## CAN hatları

### CAN adaptörü bulunamıyor

**Linux:** SocketCAN sürücüsü olan bir adaptör `ip -details link show`'da görünür (`can0`);
hattın `socketcan` arka ucu (varsayılan `auto`'nun Linux'taki karşılığı) onu kullanır. Bir
Kvaser Leaf v3'ün çekirdek sürücüsü (`kvaser_usb`; Ubuntu'da `linux-modules-extra-$(uname -r)`
içinde) onu Linux 6.9'dan itibaren tanır (Ubuntu 24.04: HWE çekirdeği). Daha eski bir
çekirdekte Kvaser'in o çekirdek için kendi SocketCAN sürücü paketini ya da `pythoncan` arka
ucuyla Kvaser'in linuxcan'ini kullanın: linuxcan `kvaser_usb`'yi kara listeye alır, bu yüzden
o kurulu olduğu sürece adaptörün `can0`'ı olmaz. Sağlık raporu CAN soketlerinin açılamadığını
söylüyorsa `can_raw`'ı yükleyin (`sudo modprobe can_raw`). Bit hızını değiştirmek root
yardımcısını ya da systemd-networkd'yi ister. Docker `can0`'ı yalnızca host ağında görür; snap
`sudo snap connect ser2netweb:can-bus` ister.

**Windows:** Kvaser Drivers for Windows'u (CANlib) kurun; hattın formu o zaman CANlib
kanallarını seri numaralarıyla listeler (pip kurulumu `ser2netweb[can]` ister). Başka bir
programın (CanKing, başka bir CANlib aracı) önce açtığı kanal o programın bit hızında kalır: o
programı kapatın ya da ser2netweb'i önce başlatın.

Ayrıntısı: *CAN hatları: ayrıntılı rehber*'de [Gereklilikler](../CAN.md#gereklilikler) ve
[Sorun giderme](../CAN.md#sorun-giderme), [Docker'da CAN hatları](../DOCKER.md#can-hatları).

## Servisler ve container'lar

### Windows servisi başlamıyor

`--install-service` servis çalışana kadar bekler ve başlarken duran bir servisi çıkış koduyla
bildirir. Nedeni servisin veri klasöründedir (varsayılan `C:\ProgramData\ser2netweb\`):
`all.log` (okunamayan bir `config.json`, kullanımda olan ya da bu bilgisayarda olmayan bir
yönetim arayüzü adresi, yüklenemeyen bir TLS dosyası) ve `service.log` (Python'un bildirdikleri);
ayrıca Olay Görüntüleyicisi → *Windows Günlükleri* → *Uygulama*, kaynak `ser2netweb`. Birden
çok kurulumun her birinin kendi `--service-name`'i ve veri klasörü olmalıdır
([Servis başlamazsa](../WINDOWS.md#servis-başlamazsa)).

### Docker: container başlamıyor ya da seri cihazı görmüyor

`devices:` altındaki bir cihaz başlatmada yoksa (açılışta takılı olmayan bir adaptör) Docker
container'ı başlatmaz, başka bir numara alan bir adaptör de içeride görünmez: compose
dosyasının hot-plug biçimini kullanın (host'un `/dev`'i, cihaz cgroup kuralları ve host'un
seri grup kimliğiyle `--group-add`). Container içinde başka bir adla verilen bir
cihaz `--group-add "$(stat -L -c %g /dev/ttyUSB0)"` ister. Windows ve macOS'teki Docker Desktop
USB cihazlarını güvenilir biçimde geçirmez: orada ser2netweb'i doğrudan çalıştırın
([Seri cihazlar](../DOCKER.md#seri-cihazlar)).

## Güncellemeler

### Güncelleme önerilmiyor

Ayarlar → *Güncellemeler* modu ve son kontrolün bulduğunu gösterir. Kontrol bir başlatmadan 15
ile 45 dakika sonra, ardından 24 saatte bir çalışır; *Şimdi kontrol et* hemen kontrol eder,
komut satırından `ser2netweb --check-update` da (çıkış kodu 0: güncel, 2: daha yeni bir sürüm
var, 1: kontrol başarısız ya da sürüm reddedildi). *Kapalı* modda, bir ön sürüm ya da daha yeni
olmayan bir sürüm için, dosyaları tutmayan (*reddedilen*) bir sürüm için hiçbir şey önerilmez.
GitHub adres başına saatte 60 API isteğine yanıt verir; bu sınıra takılan bir kontrol bekler.
İnternet erişimi yoksa sürümü bir klasörden, bir web sunucusundan ya da başka bir küme
düğümünden alın. Paketler (`.deb` / `.rpm`, winget, Homebrew, Docker, …) kendi araçlarıyla
güncellenir: şerit *Kur* yerine komutu gösterir, bir dağıtımın paketi de sonradan gelebilir
([Güncellemeler](updates.md)).

### Bir güncelleme başarısız oldu ya da geri alındı

Yeni sürüm ilk başlatmasında kendini kontrol eder; öncekinin çalıştığı gibi çalışmazsa önceki
sürüm geri konur (*geri alındı*), Ayarlar → *Güncellemeler*, pano ve *Güncelleme başarısız*
bildirimi nedenini söyler. Her adım veri klasöründeki `updates/update.log`'da (Windows servisi),
`journalctl -u ser2netweb-update`'te (Linux binary'si) ve `all.log`'dadır. Kurulumu başarısız
olan bir sürüm kendiliğinden yeniden indirilmez; bir yönetici onu yeniden deneyebilir. Elle
geri dönmek için: [Güncellemeler](updates.md); bir yükseltmenin değiştirdikleri:
[Yükseltme](upgrading.md).

## Veriler ve günlükler

### Trafik geçmişi eski kayıtları siliyor ya da disk doluyor

Her hattın geçmişi döngüseldir: boyutuna ulaşınca (varsayılan 100 MB) en eski kayıtları gider.
Geçmiş ayrıca veri diskinde boş yer bırakır — trace dosyalarının ve CAN kayıtlarının durduğu
sınır (256 MB, daha büyük bir diskin %5'i, en çok 1 GB) artı diskin %2'si (64 ile 288 MB
arası, diskin sekizde birinden asla fazla değil) — ve bunun altında önce tüm hatların en eski
parçalarını siler (`all.log` bunu yazar). Ayarlar → *Trafik geçmişi* geçmişlerin diskte
kapladığını gösterir ve boyutlar sığmıyorsa uyarır: varsayılanı ya da bir hattın boyutunu
küçültün veya bir hattın geçmişini kapatın ([Trafik geçmişi](traffic-history.md#boyutlar-ve-ayarlar)).

### Bir SFTP arşiv hedefi "sunucuyla ortak bir ana makine anahtarı türü yok" diyor

ser2netweb'in SFTP arşiv hedefleri, SSH'nin kullanımdan kaldırdığı SHA-1 RSA imzalarını
(`ssh-rsa`) artık kabul etmez: asyncssh 2.25 ve sonrası böyledir; 3.12.0'dan itibaren
çalıştırılabilir dosyalar, Docker imajı ve `.deb` / `.rpm` paketleri bu sürümle gelir; onu
getiren bir `pip install` de öyle. Yalnızca bir RSA ana makine anahtarı olan ve onu
yalnızca bu yolla imzalayan bir sunucuyla (Ed25519 ya da ECDSA ana makine anahtarı olmayan,
7.2'den eski OpenSSH ya da 2020.79'dan eski Dropbear; örneğin eski bir NAS ya da yönlendiricide)
bu hedeflerin ortak bir ana makine anahtarı türü yoktur; *Bağlantıyı sına* ve yüklemeler bunu
söyler. İki yoldan biri:

- sunucuyu güncelleyin: OpenSSH 7.2 ve sonrası aynı RSA anahtarını SHA-2 ile
  (`rsa-sha2-256`) imzalar ve onaylanmış anahtar çalışmaya devam eder; ya da
- SSH sunucusu destekliyorsa ona bir Ed25519 ya da ECDSA ana makine anahtarı verin (OpenSSH:
  `ssh-keygen -t ed25519 -f /etc/ssh/ssh_host_ed25519_key`, `sshd_config` içinde onun için bir
  `HostKey` satırı, ardından sshd'yi yeniden başlatın). RSA anahtarını onaylamış bir hedef,
  sunucunun onu yalnızca SHA-1 imzalarıyla sunduğunu söyler ve yeni anahtarı parmak iziyle
  gösterir: onu yalnızca sunucuya verilen anahtarsa onaylayın — parmak izini sunucunun
  kendisindekiyle karşılaştırın — hedefin formunda (*Düzenle*, sonra *Bağlantıyı sına*; parola
  ya da anahtar yeniden yazılarak).

Böyle bir sunucu bir RSA özel anahtarını da aynı yolla reddeder (*the server refused the user
name, password or key*): bir Ed25519 ya da ECDSA anahtarıyla ya da parolayla oturum açın
([Arşiv hedefleri](archives.md)).

Bir Ed25519 ya da ECDSA anahtarı onaylamış bir hedef, sunucu artık o türde bir anahtar
göstermediğinde *sunucu artık onaylanmış türde (…) bir ana makine anahtarı göstermiyor* der:
hiçbir şey gönderilmez. Sunucunun anahtarlarının bilerek değiştirildiğini sunucuda denetleyin
(`/etc/ssh/ssh_host_*_key.pub` dosyalarında `ssh-keygen -lf`); bugün çıkış yolu hedefi silip
yeniden eklemek, ardından sunucunun yeni anahtarını orada onaylamaktır. Yeniden eklenen hedef,
hâlâ tutulan geçmişi eski dosyaların yanına yeni dosyalar olarak bir kez daha gönderir.

### Günlükler nerede?

Veri klasöründe (her kurulumun varsayılanı:
[Komut satırı seçenekleri](command-line.md#komut-satırı-seçenekleri)'nde `--data-dir`):

- `all.log` — ser2netweb'in yaptıkları, standart çıktıda da (`journalctl -u ser2netweb`,
  `docker logs ser2netweb`);
- `audit.log` — girişler, değişiklikler, kimin ne yaptığı: Ayarlar → *Denetim kaydı*;
- `logs/<id>.log` — bir eşlemenin kendi günlüğü: **Geçmiş** → *Günlük*; `logs/can/<id>.log` —
  bir CAN hattınınki: sayfasının *Günlük* sekmesi;
- Windows servisinin `service.log`'u ve Olay Görüntüleyicisi; güncellemeler için
  `updates/update.log`.

Ayrıntısı: [Yapılandırma & durum dosyaları](configuration.md).

### Bir hatayı nasıl bildiririm?

[GitHub](https://github.com/haliskilic/ser2netweb/issues/new/choose)'da *Hata bildirimi / Bug
report* formuyla bir issue açın: ne olduğu ve oraya götüren adımlar, `ser2netweb --about`
çıktısı, nasıl kurulduğu, eşlemenin durumu ve ipucu, `all.log`'un ve eşlemenin günlüğünün
hatanın çevresindeki satırları. Yayımlamak istemediğiniz IP adreslerini, kullanıcı adlarını ve
seri numaralarını maskeleyin; parola, API token'ı ya da cluster anahtarını asla yapıştırmayın.
Sorular ve fikirler [Discussions](https://github.com/haliskilic/ser2netweb/discussions)'a; bir
güvenlik sorunu özel olarak bildirilir ([SECURITY.md](../../../SECURITY.md#türkçe)).

---

**Sonraki:** [Kurulum & Çalıştırma](install.md) · **İlgili:** [Linux seri portları](../LINUX-SERIAL.md) · [Güvenlik](security.md) · [Yapılandırma & durum dosyaları](configuration.md) · [Yükseltme](upgrading.md)
