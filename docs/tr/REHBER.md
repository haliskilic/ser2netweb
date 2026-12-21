<!-- ser2netweb — rehber (Türkçe). English: docs/GUIDE.md -->

**🌐 [Türkçe](REHBER.md) · [English](../GUIDE.md)**

# ser2netweb rehberi

ser2netweb hakkında her şey tek yerde: her özelliğin ayrıntısı, kurmanın ve çalıştırmanın
bütün yolları, web arayüzü, REST API, güvenlik, servis olarak çalıştırma ve tuttuğu
dosyalar. Kısa tanıtım [README](../../README.tr.md)'dedir. Bu rehberin bağlantı verdiği konu
rehberleri (İngilizce) daha derine iner: [CAN hatları](../CAN.md), [Docker](../DOCKER.md),
[Windows](../WINDOWS.md), [paket depoları](../PACKAGES.md),
[Linux seri portları](../LINUX-SERIAL.md),
[MQTT, Modbus ve Sparkplug B](../MODBUS-MQTT.md), [LDAP / AD ve OIDC](../SSO.md),
[reverse proxy](../REVERSE-PROXY.md),
[klasik ser2net'ten geçiş](../MIGRATING-FROM-SER2NET.md),
[sanal COM portları](../VIRTUAL-COM.md), [gizlilik](../PRIVACY.md),
[kod imzalama](../maintainers/SIGNING.md), [bir dağıtım için paketleme](../maintainers/PACKAGING.md).

## İçindekiler

- [Ekran görüntüleri](#ekran-görüntüleri) · [Amaç](#amaç)
- [Özellikler](#özellikler): [seri port ve ağ](#seri-port-ve-ağ) ·
  [Modbus ve MQTT](#modbus-ve-mqtt) · [web arayüzü](#web-arayüzü) ·
  [gözlemlenebilirlik ve trace](#gözlemlenebilirlik-ve-trace) ·
  [bildirimler](#bildirimler) · [güvenlik ve hesaplar](#güvenlik-ve-hesaplar) ·
  [REST API ve LAN cluster](#rest-api-ve-lan-cluster) · [CAN](#can) ·
  [paketler ve platformlar](#paketler-ve-platformlar)
- [Gereklilikler](#gereklilikler)
- [Kurulum & Çalıştırma](#kurulum--çalıştırma):
  [standalone binary](#standalone-binary-başka-hiçbir-şey-kurmak-gerekmez) ·
  [winget, Scoop, Chocolatey](#windows-paket-yöneticileri-winget-scoop-chocolatey) ·
  [.deb / .rpm](#linux-paketleri-deb--rpm) ·
  [apt, dnf, zypper](#paket-depoları-apt-dnf-zypper) · [pipx / pip](#pipx--pip) ·
  [Homebrew](#homebrew-macos-linux) · [AUR](#arch-linux-aur) · [Snap](#snap) ·
  [komut satırı seçenekleri](#komut-satırı-seçenekleri) ·
  [ortam değişkenleri](#ortam-değişkenleri) ·
  [offline kurulum](#offline-kurulum-internetsiz-makine) ·
  [kaynak kurulumu yükseltmek](#kaynak-kurulumu-yükseltmek) · [Docker](#docker) ·
  [klasik ser2net'ten geçiş](#klasik-ser2netten-geçiş)
- [Kullanım](#kullanım):
  [başka programlarla paylaşılan seri portlar](#başka-programlarla-paylaşılan-seri-portlar-linux)
- [Canlı ve varsayılan ayarlar](#canlı-ve-varsayılan-ayarlar)
- [Seri ve ağ hatlarının trafik geçmişi](#seri-ve-ağ-hatlarının-trafik-geçmişi):
  [neler kaydedilir](#neler-kaydedilir) ·
  [sanal cihaz olarak oynatma](#sanal-cihaz-olarak-oynatma)
- [Konsol komutları ve diziler](#konsol-komutları-ve-diziler)
- [Değişiklik geçmişi](#değişiklik-geçmişi)
- [Trafik içeriği uyarıları](#trafik-içeriği-uyarıları)
- [Önyükleyici ortamı](#önyükleyici-ortamı)
- [CAN hatları](#can-hatları)
- [Trafik geçmişi](#trafik-geçmişi): [diğer düğümler ve Tüm
  geçmiş](#diğer-düğümler-ve-tüm-geçmiş)
- [REST API](#rest-api)
- [Güvenlik](#güvenlik): [LAN cluster](#lan-cluster) · [kümeyi yükseltme](#kümeyi-yükseltme)
- [Servis olarak çalıştırma](#servis-olarak-çalıştırma):
  [2.9.x'ten yükseltme](#29xten-yükseltme) · [1024 altı portlar](#1024-altı-portlar) ·
  [aynı makinede birden çok kurulum](#aynı-makinede-birden-çok-kurulum) ·
  [saat senkronizasyonu](#saat-senkronizasyonu)
- [Güncellemeler](#güncellemeler)
- [Yapılandırma & durum dosyaları](#yapılandırma--durum-dosyaları)
- [Test](#test) · [Lisans](#lisans)

---

## Ekran Görüntüleri

**Pano — eşlemeler, canlı durum, arama ve toplu işlemler, LAN cluster paneli:**

![Pano](../screenshots/tr/02-dashboard.png)

**LAN cluster — tüm düğümlerin eşlemeleri tek tabloda; düğüm sağlığı + uzaktan başlat/durdur:**

![Cluster](../screenshots/tr/06-cluster.png)

**CAN hattı — canlı trace, hata sayaçları ve hat yükü; kimlikler, sinyaller, teşhis ve bit zamanlaması sekmelerde:**

![CAN hattı](../screenshots/tr/can-02-trace.png)

| Eşleme ekleme (tüm seri/ağ seçenekleri) | Tarayıcı-içi seri konsol, hex görünümü |
|---|---|
| ![Eşleme formu](../screenshots/tr/03-add-mapping.png) | ![Konsol](../screenshots/tr/05-console.png) |

| Ayarlar → Bildirimler | Giriş |
|---|---|
| ![Ayarlar](../screenshots/tr/04-settings.png) | ![Giriş](../screenshots/tr/01-login.png) |

---

## Amaç

Endüstriyel cihazlar, PLC'ler, ölçüm aletleri, GPS/modem, mikrodenetleyiciler ve
konsol portları çoğunlukla **seri (RS-232/485/USB-serial)** haberleşir. Bu cihazlara
ağdaki herhangi bir bilgisayardan erişmek için her seri portu bir **TCP/UDP uç
noktasına** köprülemek gerekir. `ser2netweb` bunu yapar ve tüm yönetimi **parola
korumalı bir web arayüzünden** sunar — komut satırı veya elle config dosyası
düzenlemeye gerek yok.

**Tipik kullanım senaryoları:**
- Bir sunucuya bağlı 10+ USB-serial cihazı ağdaki uygulamalara açmak
- SCADA / Modbus-RTU cihazlarını uzak istemcilere ulaştırmak (raw veya RFC2217)
- Cihaz konsollarına (switch, router, gömülü kart) ağdan erişim
- Uzak baud/parity değişimi gereken cihazlar için RFC2217
- İki seri portu birbirine köprüleme (serial↔serial)
- Laboratuvardaki bir CAN hattını (Kvaser Leaf v3 gibi bir USB-CAN adaptörünü)
  geliştiricilerin bilgisayarlarına açmak

**Rehberler** (`docs/` altında, İngilizce): [Docker](../DOCKER.md) ·
[Linux paket depoları](../PACKAGES.md) ·
[Windows](../WINDOWS.md) · [Linux seri portları](../LINUX-SERIAL.md) ·
[CAN hatları](../CAN.md) ·
[reverse proxy](../REVERSE-PROXY.md) ·
[MQTT, Modbus noktaları ve Sparkplug B](../MODBUS-MQTT.md) ·
[LDAP / AD ve OIDC ile giriş](../SSO.md) ·
[klasik ser2net'ten geçiş](../MIGRATING-FROM-SER2NET.md) ·
[istemcide sanal COM port](../VIRTUAL-COM.md) · [gizlilik](../PRIVACY.md) ·
[kod imzalama](../maintainers/SIGNING.md) ·
[bir dağıtım için paketleme](../maintainers/PACKAGING.md).

---

## Özellikler

### Seri port ve ağ

- **Taşıma modları:** TCP **sunucu** (dinleme), TCP **istemci** (dışarı bağlanma),
  **UDP**, ve **serial↔serial** köprüleme. TCP köprüleri için isteğe bağlı **TLS**
  (istemci sertifikaları, CA dosyası ya da parmak iziyle sunucu denetimi: bkz. Güvenlik). UDP,
  cihazın çıktısını izinli bir IP'den gelen son datagram'ın göndericisine ya da her zaman
  sabit bir yanıt adresine (**Yanıt gönderilecek IP** ve **Yanıt gönderilecek port**) gönderir; **karşı uç zaman aşımı** sessiz kalan
  göndericiyi unutturur. **Cihazın çıktısını ayrıca şuraya gönder** çıktıyı her zaman (kimse
  göndermeden önce de, kim gönderirse göndersin) alan başka hedefleri listeler
  (`udp_targets`, `IP:port`): bir yerel ağın yayın adresinde UDP 10110'a NMEA 0183 akışı
  (**Broadcast'e izin ver** ile, `udp_broadcast`), bir multicast grubu, birkaç makine.
  Datagram'lar seri portu en fazla 64 KiB'lık bir kuyrukta bekler: hattan hızlı gönderen
  birinin bunu aşan datagram'ları atılır, sayılır ve loglanır. UDP her zaman raw'dır
  (kayıtlı bir `telnet` `raw` okunur; fiilen hep böyle çalışıyordu) ve bir kapatma dizesinin
  kapatacağı bağlantısı yoktur. Hiçbir etkisi olmayan bir ayar — bu, serial↔serial köprüde
  MQTT, okuma noktası olmayan bir Modbus gateway'de MQTT — eşleme başlarken loglanır,
  düzenleme formunda ve REST API yanıtındaki `warnings`'te gösterilir.
- **Protokoller:** `raw`, `telnet` (8-bit temiz), `rfc2217` (uzaktan canlı
  baud/parity/databit/stopbit/akış kontrolü değişimi), `modbus` (RTU↔TCP gateway). Portun
  yerine getiremediği bir RFC 2217 isteği (bozuk ya da ayrılmış bir değer veya seri portun
  reddettiği bir değer) RFC 2217'nin dediği gibi güncel ayarla yanıtlanır ve portu olduğu
  gibi bırakır; istemci bağlı kalır. Kaybolan seri port yeniden açılırken de RFC 2217
  istemcisi bağlı kalır ve yeniden açılan port onun ayarlarını alır; istenirse istemci
  ayrılınca port eşlemenin ayarlarına döner (bkz.
  [`docs/VIRTUAL-COM.md`](../VIRTUAL-COM.md)). 1 KiB'tan uzun bir telnet ya da RFC 2217
  alt müzakeresi (gerçekleri birkaç bayttır) o istemcinin oturumunu sonlandırır; nedeni
  log'a yazılır. **Seri BREAK:** telnet istemcisinin BREAK'i (IAC BRK: PuTTY'de *Special
  Command → Break*, telnet'te `send brk`) ve RFC 2217 istemcisininki (SET-CONTROL BREAK
  on/off ya da IAC BRK), kendilerinden önce gönderilen veriden sonra seri hatta ulaşır
  (telnet BREAK'i 0,25 sn sürer); salt okunur eşleme BREAK göndermez, bir RFC 2217
  istemcisinin açık bırakıp ayrıldığı BREAK de kapatılır. Raw TCP'de bant içi BREAK yoktur.
  Komutlar veriyle sıralarını korur: istemcinin bir RFC 2217 ayar değişikliğinden önce
  gönderdiği veri eski ayarla çıkar. RFC 2217 istemcisi ayrıca SIGNATURE'a (`ser2net` ya da
  eşlemenin **RFC 2217 imzası**), BREAK / DTR / RTS ve gelen yön akış kontrolü sorgularına
  ve hat/modem durumu maskelerine yanıt alır; akış kontrolü aynı anda tek moddadır.
  Desteklenmeyen bir telnet seçeneği her istendiğinde reddedilir.
- **Client-side sanal COM:** uzaktaki portu yerel `COMx`/`tty` olarak göstermek için
  reçeteler (pyserial `rfc2217://`; Linux'ta rfc2217 eşlemesi için ttynvt, raw eşleme için
  `socat`; Windows'ta com0com + hub4com'un `com2tcp-rfc2217.bat`'ı, HW VSP3) — bkz.
  [`docs/VIRTUAL-COM.md`](../VIRTUAL-COM.md).
- **Tam seri yapılandırma:** baud (custom dahil), data bit, parity, stop bit, akış
  kontrolü (none/RTS-CTS/XON-XOFF/DSR-DTR), açılışta RTS/DTR, port kilitleme ve RS-485
  donanım auto-RTS (Linux `TIOCSRS485`: aç + TX öncesi/sonrası gecikme + TX'te RTS seviyesi).
  `on` / `off` seçilen RTS ya da DTR, port açıldığı andan itibaren o durumdadır (`keep`
  sürücünün varsayılanını, yani açığı bırakır). Bu yüzden Windows'ta `off` seçilen hat hiç
  darbe vermez; Linux'ta ise port açılırken DTR ile RTS'yi çekirdeğin kendisi yükseltir,
  `off` bu darbeyi yalnızca kısaltır ve DTR ile resetlenen bir kartın (Arduino) her açılışta
  resetlenmesini önleyemez. Portun kabul etmediği bir ayar (çoğu USB adaptörde RS-485, modem
  hattı olmayan bir portta RTS/DTR) portun açılmasını engellemez: pano bunu eşlemenin
  durumunun altında gösterir, eşlemenin log'u bir kez yazar; kabul edilmeyen RS-485 modu
  yeniden kapatılır, böylece portun ayarlarındaki sonraki değişiklikler (bir RFC 2217
  istemcisinin baud hızı) çalışır.
- **Port kilitleme (Linux, macOS):** varsayılan olarak açık **Portu kilitle (flock)**, diğer
  ser2netweb eşlemelerini ve portu aynı şekilde kilitleyen programları (picocom, tio,
  miniterm) dışarıda tutar; ama minicom'u, hiç kilit kullanmayan programları (`cat`, `stty`,
  script'ler), oturum açma istemini ya da ModemManager'ı tutmaz. Varsayılan olarak kapalı
  iki seçenek, klasik ser2net'in yaptığı gibi daha fazlasını dışarıda tutar: **Port açıkken
  diğer programları dışarıda tut** (`TIOCEXCL`: başka bir programın açma denemesi root'unki
  dışında "meşgul" hatasıyla başarısız olur) ve **Başka bir programın UUCP kilit dosyasıyla
  kilitlediği portu açma** (minicom, cu: `/run/lock` ya da `/var/lock` içindeki `LCK..`
  dosyaları yalnızca okunur; ser2netweb kilit dosyası oluşturmaz ve hiçbirini silmez; pano
  kilitleyen programın adını söyler). Windows'ta bir port her zaman yalnızca tek bir
  programda açıktır ve bunların etkisi yoktur. Docker'da `--device` ile verilen port
  container'ın kendi cihaz düğümüdür ve flock düğümü kilitler; bu yüzden host'taki
  programları dışarıda tutması beklenmez (`-v /dev:/dev` ile düğüm host'unkidir);
  `TIOCEXCL` ise portun kendisi için geçerlidir.
- **Canlı port listesi:** ayrıcalık gerektirmez. Her 2 sn'de ucuz bir kontrol bir portun
  gelip gelmediğine bakar (Linux: sysfs'teki tty cihazları ve `/dev/serial` linkleri;
  Windows: kayıt defterinin listelediği COM portları); portlar yalnızca o zaman, arayüz ya
  da API 2 sn'den eski bir liste gösterecekken ve en az dakikada bir yeniden taranır.
  Linux'ta yalnızca pyserial'ın baktığı adlar değil, çekirdekteki her seri sürücünün portu
  listelenir (`/proc/tty/drivers`); böylece kartın kendi UART'ları da görünür (i.MX'te
  `ttymxc*`, `ttyLP*`, Jetson'da `ttyTHS*`, Zynq'te `ttyPS*`, `ttyMSM*`, `ttyMAX*`, 6.5
  öncesi kernel'lerde Raspberry Pi'nin `ttyS0`'ı ...). Arkasında donanım olmayan `ttyS`
  portları gizlenir; udev'in adları gösterilir ve seçilebilir: `/dev/serial/by-id` (seri
  numarasına göre: hangi USB soketinde olursa olsun yeniden takmaya dayanır) ve
  `/dev/serial/by-path` (USB soketine göre: adaptör aynı sokette kaldıkça doğrudur). by-id
  adı üretici, model ve seri numarasından oluşur; bu yüzden kendi seri numarası olmayan
  özdeş adaptörler (CH340, çoğu PL2303, hepsi aynı numarayı taşıyan klonlar) tek bir adı
  paylaşır, udev onu birine verir ve hangisine verdiği reboot ya da yeniden takmayla
  değişebilir: *Algılanan seri portlar* listesi böyle adaptörleri işaretler (`aynı USB kimliği`,
  `by-id benzersiz değil`), form da bunu söyler; bunları USB soketine göre bağlayın.
  Eşleme formunda Cihaz'ın yanındaki ↻ formu kapatmadan portları yeniden listeler, **Başka
  bir cihaz yolu…** ise listede olmayan bir yolu alır (bir kartın `/dev/ttymxc1` gibi
  UART'ı, henüz takılmamış bir adaptör, Windows'ta bir `\\.\` adı); `/dev/serial0` gibi
  ayarlı bir link, gösterdiği cihazla birlikte görünür (`/dev/serial0 → /dev/ttyS0`) ve o
  portun kullanımda sayılmasını sağlar.
- **Cihazı USB kimliğiyle bulma:** eşleme formundaki kutu işaretlenince adaptör VID:PID
  (+ seri no) ile bağlanır; çıkarılıp takılınca `ttyUSB0`→`ttyUSB1` ya da COM numarası
  değişse de eşleme doğru cihazı açar. Kendi seri numarası olmayan özdeş adaptörler (CH340,
  çoğu PL2303) ve çok portlu bir çipin kanalları (FT4232H) aynı kimliği taşır: bunlardan
  ayarlı port aralarındaysa o, değilse başka bir eşlemenin açık tutmadığı ilki açılır ve
  pano tahmin yapmak zorunda kaldığını söyler. Bağlı adaptör yokken portunu artık başka bir
  USB adaptörü almışsa o açılmaz: bağlı adaptör geri gelene ya da eşleme yeni adaptöre
  bağlanana kadar (kutunun işaretini kaldırıp yeniden işaretleyin, kaydedin) eşleme
  `cihaz yok` gösterir.
- **IP seçici:** makineye atanmış IP'ler (tüm arayüzler, localhost, iki ailenin LAN
  adresleri) veya custom.
- **IPv4 ve IPv6:** `0.0.0.0`'daki bir eşleme yalnızca IPv4, `::`'daki yalnızca IPv6
  istemcileri alır (TCP'de de UDP'de de, Linux'ta da Windows'ta da); **Tüm arayüzler
  (IPv4 + IPv6)** ikisini birden alır (`config.json`'da ve REST API'de
  `"bind_ip": "0.0.0.0", "dual_stack": true`; 2.9'dan eski bir sürüm bunu `0.0.0.0` olarak
  okur). `0.0.0.0` ve `::` birer aileyi aldığından birindeki bir eşlemeyle ötekindeki bir
  başkası aynı portu paylaşabilir. `::1` (IPv6 localhost) da `127.0.0.1` gibi bir dinleme
  IP'sidir. IPv6 adresleri port yanında köşeli parantezle yazılır (`[::1]:4001`). Eski bir
  sürümden gelen, Linux'ta `::`'da dinleyen bir UDP eşlemesi IPv4 datagramlarını da
  alıyordu: `dual_stack` açık olarak gelir, yani almaya devam eder (yapılandırma yeniden
  kaydedilene kadar açılış log'u bunu söyler); `dual_stack` olmadan gönderilen biri de öyle
  (bir REST API betiği, eski bir küme düğümü).
- **Eksik ya da meşgul seri cihaz:** cihaz yokken (çıkarılmış, henüz tanınmamış) eşleme
  `cihaz yok`, açık port az önce kaybolduğunda ya da başka bir nedenle açılamadığında
  `yeniden bağlanıyor` gösterir; birkaç saniyede bir (en fazla yaklaşık 10 sn arayla), port
  listesi yeni bir cihaz gördüğünde ise hemen yeniden denenir (yeniden takılan bir adaptör
  yaklaşık 2 sn içinde kullanılır). USB kimliğine bağlı bir eşleme, her denemede portları
  taramak yerine cihazını bu listede bulur. Log, her denemede bir satır yazmak yerine ilk
  hatayı ve hatanın her değişmesini, aynı hatayı ise yalnızca 15 dakikada bir, ne zamandan
  beri kaç denemenin başarısız olduğuyla birlikte yazar; port yeniden açılınca ne kadar süre
  kapalı kaldığını söyler (başarısız olmayı sürdüren dışa bağlantılar için de aynısı).
  `/api/v1/status`, açılamayan denemeleri (`open_failures`) ve açık portun kaybedilmesini
  (`device_lost`) ayrı sayar; `reconnects` eskisi gibi ikisini birden sayar. Pano,
  söyleyebildiğinde hatanın altında ne anlama geldiğini de yazar (`/api/v1/status` içinde
  `hint`; `last_error` pyserial'ın metni olarak kalır): "Permission denied" için cihazın ait
  olduğu grubu, cihazın kendisinden okuyarak (`dialout`, Arch'ta `uucp`, …), ve neyin eksik
  olduğunu (kullanıcı o grupta değil, ser2netweb başladıktan sonra eklendi, container'da o grup
  yok: `--group-add <gid>`); kullanımdaki bir port için onu hangi eşlemenin açık tuttuğunu
  ya da başka bir programın ne tür bir kilit tuttuğunu. Aynı `hint`, sistemin bir dinleyicinin
  portunu neden reddettiğini de söyler (`CAP_NET_BIND_SERVICE` olmadan 1024 altı, Windows'un
  tuttuğu bir port): REST API'de İngilizce, panoda sayfanın dilinde ve genel cümlenin
  yerine.
- **Dinleyiciler kendiliğinden açılır:** başlarken adresini kullanamayan bir eşleme
  (açılışta IP henüz atanmamış ya da port hâlâ dolu) `error` durumunda "N sn sonra yeniden
  denenecek" gösterir ve çalışana kadar en fazla 30 sn arayla yeniden başlatılır (Durdur
  bunu bitirir). Seri portu ve MQTT bağlantısı ancak dinleyicisi açıldıktan sonra açılır;
  denemeler cihaza dokunmaz.
- **Erişim kontrolü (eşleme başına):** izinli IP/CIDR listesi, **yüksek-öncelikli**
  istemci IP'leri (doluyken eski istemciyi atar), max bağlantı, eski-kullanıcıyı-at (yeni
  istemci öncelikli olmayan en eskiyi atar, öncelikli bir istemciyi asla: yalnızca
  öncelikli istemciler bağlıyken reddedilir), salt-okunur, banner, open/close string,
  `closeon` (Modbus gateway banner, open/close string ve `closeon` kullanmaz).
- **Bağlantı yaşam döngüsü (eşleme başına, TCP):** **TCP keepalive ile ölü bağlantı
  tespiti** — FIN/RST göndermeden kaybolan istemci ya da uzak sunucu (elektrik kesintisi,
  kablo çekilmesi, Wi-Fi/VPN/NAT düşmesi) artık sonsuza dek `ESTABLISHED` kalmaz:
  varsayılan ayarlarla (açık · 60 sn boşta · 10 sn aralık · 3 deneme) ~90 sn içinde
  düşürülür ve yuvası boşalır — cihaz veri gönderirken de (Linux `TCP_USER_TIMEOUT`).
  Ayrıca dışa bağlanmada **bağlantı zaman aşımı** (varsayılan 10 sn), **Boşta zaman aşımı**
  ve **En uzun bağlantı süresi** (ör. 24 sa); her kopuş nedeniyle loglanır. Varsayılan
  olarak seri cihaz yokken (çıkarılmış, yeniden bağlanıyor) TCP istemcileri bağlı kalır ve
  yenileri kabul edilir; bu arada gönderdikleri atılır ve sayılır (`bytes_dropped`).
  **Seri cihaz yokken istemcilerin bağlantısını kes** (`network.disconnect_without_device`,
  raw / telnet / rfc2217, varsayılan kapalı) açıkken port gidince istemcilerin bağlantısı
  kesilir ve port geri gelene kadar yeni gelenler (RFC 2217 istemcisinin beklediği kısa
  sürenin, `options.rfc2217_net_timeout_s`, ardından) reddedilir; böylece bir poller, bir
  SCADA master'ı ya da sanal COM yönlendiricisi kesintiyi görür. Dışarı bağlanan eşleme de
  o zaman yalnızca portu açıkken bağlanır.
- **Cihazı paylaşma** (her biri eşleme başına, varsayılan kapalı):
  - **Paketleme** (raw protokolü: TCP sunucu, dışarı bağlanma, UDP): cihazın çıktısı
    okunduğu gibi değil, çerçeveler halinde iletilir. Bir çerçeve, cihazdan **Paketleme
    boşluğu (ms)** kadar süre bayt gelmeyince (`options.pack_gap_ms`), **Paketleme
    ayırıcısı** ile (`pack_delimiter`; baytlar sorgu dizesindeki gibi yazılır: `\r\n`,
    `\x03`; ayırıcı kendi çerçevesinde kalır) ya da **Paketleme çerçeve boyutu**na
    (`pack_max_bytes`; 0 ise 4096) ulaşınca biter; hangisi önce gelirse. Bir UDP eşlemesi
    her çerçeve için tek datagram gönderir; böylece bir telgraf ya da bir NMEA cümlesi
    bütün olarak ulaşır. Boşluk olmadan yalnızca ayırıcı ya da boyut ayarlıysa yarım
    kalan çerçeve 1 sn bayt gelmeyince gönderilir; hiçbir şey sonsuza dek bekletilmez.
    Konsol, hex görünümü, trace ve MQTT veriyi yine okunduğu gibi alır; kapatma dizesi
    çerçevelerde aranır.
  - **Tek yazan, salt okunur dinleyiciler:** **Yazabilen istemci IP'leri / CIDR'lar**
    (`network.writer_client_ips`, TCP sunucu ve UDP) ayarlıyken cihaza yalnızca bu
    adreslerden gelen istemciler gönderir; kabul edilen diğer her istemci yalnızca cihazın
    çıktısını alır. Bir dinleyicinin gönderdiği atılır ve sayılır (`bytes_dropped`),
    eşlemenin log'u bunu bağlantı başına bir kez (UDP'de adres başına bir kez) söyler ve
    pano istemciyi işaretler (durumda `listen_only`). İzin listesi, öncelikli istemciler ve
    **Salt okunur** (kimse yazmaz) eskisi gibi çalışır; yalnız **En fazla bağlantı**
    dolduğunda bir dinleyici (**Eski istemciyi at** ile ya da öncelikli istemci olarak)
    yalnızca başka bir dinleyicinin yerini alır, hiçbir zaman yazanınkini almaz; bir telnet / RFC 2217 dinleyicisi
    BREAK de gönderemez, hat ayarlarını da değiştiremez. MQTT yazmaları ve web konsolu
    istemci sayılmaz. UDP'de cihazın çıktısı son gönderen yazana (ya da yanıt adresine)
    gider: bir dinleyicinin datagramı onu karşı taraf yapmaz, yani bir dinleyici çıktıyı
    yazandan devralamaz; dinleyicilere de çıktı gitsin isterseniz onları UDP hedefi olarak
    ekleyin.
  - **Seri portu yalnızca bir istemci bağlıyken aç** (`network.open_on_connect`, TCP
    sunucu, raw / telnet / rfc2217): eşleme port kapalıyken dinler (pano *istemci
    bekleniyor* der, durumda `"waiting": true`), portu ilk istemci için açar (istemci port
    açılınca kabul edilir, böylece ilk gönderdiği kaybolmaz; port
    `options.rfc2217_net_timeout_s` içinde açılamazsa istemci geri çevrilir; eşleme o zaman
    beklerken nedeniyle birlikte *cihaz yok* olarak kalır, bildirimler bir kez *cihaz
    koptu*, *cihaz geri geldi*yi de ancak işe yarayan bir açılıştan sonra der) ve son
    istemci ayrıldıktan **Son istemciden sonra portu açık tut (sn)** (`port_linger_s`,
    varsayılan 2) kadar sonra kapatır; arada başka bir program cihazı kullanabilir. Açılış
    dizgesi o zaman her açılışta gönderilir, RTS / DTR de her seferinde ayarlanır. Web
    konsolu istemci sayılır; hex görünümü, MQTT ve sorgu dizesi portu açmaz.
  - **Port havuzları** (klasik ser2net'in rotator'ları; **Ayarlar → Port havuzları**,
    `config.json`'da `pools`): birkaç eşleme için dinlenen tek bir TCP portu. Bir eşleme
    havuza havuzun adıyla katılır (**Port havuzu**, `network.pool`: TCP sunucu, raw /
    telnet / rfc2217, TLS'siz — havuzun portu düz TCP'dir) ve kendi portunu korur. Havuzun
    portuna gelen her istemci, eşlemelerin sırasıyla, boş bağlantısı olan ilk üyeye verilir
    (`rotate` ile, ser2net'teki gibi son istemciyi alan üyeden sonra başlanarak) ve o
    andan sonra o eşlemenin istemcisidir (izin listesi, protokolü, karşılama mesajı,
    zamanlayıcıları). Bir üyenin seri portunun açılmasını bekleyen istemci (yalnızca
    istemci bağlıyken açma, RFC 2217) beklerken o üyenin bağlantısını tutar; böylece aynı
    anda bağlanan istemciler farklı üyelere gider. Portu zamanında açılamayan üye
    istemciyi sıradakine bırakır. Havuzun istemcisi için kimse atılmaz; bütün üyeler
    kullanımdaysa istemci `Busy: every port of the pool is in use.` satırını okur ve
    bağlantısı kesilir;
    havuz bunu sayar (`refused`) ve loglar. Ayarlar paneli ve `GET /api/v1/pools` her
    havuzun durumunu, üyelerini ve kaçının kullanımda olduğunu gösterir. Havuz kendi
    adresinde dinler: 127.0.0.1'deki bir üyeye (örneğin bir SSH tüneli için) 0.0.0.0'daki
    bir havuz üzerinden ağdan ulaşılır. Böyle bir havuzu ya da üyeyi kaydetmek bunu söyler
    (Ayarlar, eşleme formu, REST yanıtında `warnings`, all.log); kayıt reddedilmez ve
    üyenin izin listesi yine geçerlidir.
  - **Dışarı bağlanmada yedek hedefler:** **Diğer hedefler** (`network.remote_targets`, en
    fazla 8 `sunucu:port` girdisi) uzak sunucuya ulaşılamayınca sırayla, her biri bağlantı
    zaman aşımıyla denenir; bağlantı yanıt veren hedefte kalır, o da koparsa listede
    devam edilir (sondan başa dönülür); hiçbiri yanıt vermezse alışılmış bekleme uygulanır.
    **İlk hedefe dönüş (sn)** (`failover_return_s`, 5 ile 86400 arası) ayarlıyken bağlantı
    başka bir hedefteyken ilk hedef bu aralıkla yeniden denenir ve yanıt verince bağlantı
    ona geri döner (diğeri için kuyrukta bekleyen önce gönderilir). Pano ve durumdaki
    `link_target` kullanılan hedefi gösterir. TLS'te her hedefin sertifikası o hedefin
    adını taşımalıdır.

  Eski bir sürüm bu ayarları yok sayar ve `config.json`'ı kaydederken onları (ve `pools`'u)
  dışarıda bırakır (`backups/` dosyayı olduğu gibi saklar): sürüm düşürüldüğünde eşlemeler
  bu ayarlar yokken olduğu gibi çalışır — veri geldiği gibi iletilir, her istemci yazar,
  port açık tutulur, havuz portu yoktur, yalnızca uzak sunucuya bağlanılır. Filo görünümü,
  eski sürüm çalıştıran bir düğümdeki eşleme için bu alanları sunmaz.
- **Dışa bağlanma durumu:** dışa bağlanan bir eşlemenin durumu seri tarafı göstermeye devam
  eder; uzak sunucuyla bağlantısı yanında gösterilir ("bağlantı yok" ve nedeni, Sorunlu
  filtresi bunu sayar; "bağlanıyor"), `/api/v1/status`'ta (`link`: `connecting` / `up` /
  `down`, `link_error`, `link_since`, `connect_failures`) ve filo görünümünde de. Kapanıp
  hemen yeniden kurulan bir bağlantı (maksimum bağlantı süresi, idle timeout) kesinti sayılmaz.
- **Klasik ser2net'ten geçiş:** `ser2net.yaml` (4.x) ve `ser2net.conf` (3.x) dosyaları
  Ayarlar → *Eşlemeleri dışa / içe aktar* ile önizlemeli olarak alınır; önizleme her eşlemenin içe aktarma
  sonrası halini (açık ya da kapalı, TLS, her istemci ya da kaç izinli adres, salt okunur)
  kendi uyarılarıyla birlikte kendi satırında gösterir, uygulandığında uyarılar log'a
  yazılır. Karşılığı olmayan seçenekler uyarı olarak gösterilir, burada daha açık hale
  gelecek bir bağlantı (gtlssh girişi, `CA=`
  dosyası bu makinede olmayan TLS istemci sertifikası, sertifikası bu makinede olmayan TLS,
  yalnızca yazılan cihaz) kapalı olarak gelir; CA dosyası burada olan
  `ssl(clientauth,CA=...)` istemci sertifikalarını denetlemeye devam eder (**İstemci CA
  sertifika dosyası**). ser2net'in port kilitleri de aktarılır: 4.x `flock` (varsayılan açık)
  **Portu kilitle** ile **Port açıkken diğer programları dışarıda tut** olur, `uucplock`
  (varsayılan açık; 3.x'te her zaman) **Başka bir programın kilitlediği portu açma** olur;
  bir uyarı da hâlâ farklı olanı söyler (eşleme portunu başladığı andan itibaren açık tutar
  ve kilit dosyası oluşturmaz). Dinleme adresleri ailesini korur (`ipv6,::1` `::1` kalır,
  adressiz `ipv6` yalnızca IPv6 için `::` olur; IPv4 istemcilerini de alan bir IPv6 soketi
  olan `ipv6n4` ise **Tüm arayüzler (IPv4 + IPv6)** olur). İkisini de belirtmeyen bir accepter (`tcp,2000`)
  ser2net'te IPv4 ve IPv6 istemcileri alıyordu; burada `0.0.0.0` olarak, yalnızca IPv4 için
  gelir ve bir uyarı **Tüm arayüzler (IPv4 + IPv6)**'ya geçirilebilecek olanları sayar. Bir
  RFC 2217 bağlantısının imzası (4.x `signature`, 3.x `SIGNATURE`) **RFC 2217 imzası** olur;
  `hangup-when-done` ve `nobreak` saklanır ama burada etkisi yoktur (port bağlantılar
  arasında açık kalır), içe aktarma da bunu söyler. Aynı dosya sonradan yeniden
  birleştirilirse yalnızca dosyanın söyledikleri alınır, eşlemelerde burada ayarlananlar
  korunur (USB kimliği, RS-485, MQTT, Modbus noktaları; kapalı bir eşleme kapalı kalır; RFC
  2217 imzası yalnızca ilk içe aktarmayla gelir); bind IP, izinli istemciler ve salt okunur
  ayarı dosyadan yalnızca eşlemeyi daha açık yapmıyorsa alınır, TLS hiç kapatılmaz: hiçbir
  eşleme daha açık hale gelmez ve önizleme her güncellemenin neyi değiştirip neyi
  koruduğunu listeler.

### Modbus ve MQTT

- **Modbus ağ geçidi:** Modbus/TCP master'larını seri Modbus/RTU slave'lere köprüler —
  çoklu master, paylaşımlı bus'ta transaction serileştirme + transaction-id koruması,
  RTU yanıtı yanıt süresi içinde gelmezse `0x0B` (gateway-timeout) exception; süre, istek
  hatta tamamen gönderildikten sonra başlar ve eşleme formunun Seçenekler bölümünde
  ayarlanır (varsayılan 1 sn, 0,01–60 sn). Bir yanıt, başlığının söylediği uzunluğa
  ulaşınca biter (başlığı uzunluk vermeyen FC8, FC43 ya da kullanıcı tanımlı fonksiyon
  kodlarında hat 50 ms sessiz kalınca); USB adaptörlerin gecikmesi ya da Windows'un saati
  yanıtları bölmez. Yanıt isteğe uymalıdır (aynı fonksiyon ya da onun exception'ı, okunan
  adede uyan bayt sayısı, yazmanın yankısı); zamanında yanıt alamayan bir istekten sonra
  gateway, sıradaki isteği göndermeden önce hattın 250 ms'ye kadar (en çok yanıt süresi
  kadar) sessiz kalmasını bekler; geç gelen bir yanıt böylece sıradaki master'a ya da poll
  noktasına verilmez, atılır ve geç kalan slave loglanır. Yanıt olmayan baytlar atılır;
  trace'te `ser>drop` olarak, konsolda ve hex görünümünde görünür. Broadcast (unit 0) bir
  yazma (FC5/6/15/16/22) hatta gönderilir ve 200 ms'lik dönüş beklemesinden (en çok yanıt
  süresi kadar) sonra bir slave'in vereceği yankıyla yanıtlanır; unit 0'a okuma hatta hiç
  gitmeden hemen `0x0B` alır. Seri port kaybolursa (USB adaptör çıkarıldığında)
  master'lar bu sürede hemen `0x0A` (gateway yolu yok) alır (o anda yanıt bekleyen istek
  de) ve port, her eşlemede olduğu gibi yeniden açılır (durum `reconnecting`, cihaz
  kayboldu/geri geldi bildirimleri).
  Master'lar diğer istemciler gibi kabul edilir (izinli IP'ler, max bağlantı, öncelikli
  IP'ler, eski-kullanıcıyı-at); **salt okunur** bir gateway okuma olmayan her isteği
  (FC5/6/15/16/22/23 gibi yazmalar, slave'i yeniden başlatan ya da susturan tanılama
  komutları, bilinmeyen fonksiyon kodları) hatta göndermeden `0x01` exception ile yanıtlar.
  Banner, open/close string ve `closeon` burada kullanılmaz (Modbus çerçevelerini bozar).
  **Edge modu:** coil ve register'ları periyodik okuyup MQTT'ye yayınlar (bool,
  uint/int 16/32/64, float 32/64, metin, register'ın tek biti, ölçek, kelime sırası:
  aşağıda Modbus noktaları); `"writable": true` noktalar MQTT'den yazılır
  (`<topic>/<nokta>/set`, yalnızca o noktaya tek değer: coil için FC5, holding register için
  kendi register'larına FC6/FC16; JSON liste ya da başka bir metin `.../set/result`'ta
  `error: …` alır). Unit 0'daki bir nokta okunmaz; ona yazma broadcast
  olarak gider ve geri okunmaz. Eşleme formu ve log, unit 0'daki ve seri hattın ayırdığı
  248–255 unit'lerindeki noktalar için uyarır. **Salt okunur** bu yazmaları da reddeder
  (`error: mapping is read-only`; reddedilen DCMD loglanır); MQTT'den yazma alan eşlemeler
  panoda **CMD** etiketiyle gösterilir (bkz. Güvenlik: kimin komut gönderebileceğine broker
  karar verir). Noktalar unit unit okunur ve her unit'in sağlığı izlenir: art arda 3
  okumada noktalarının hiçbirine yanıt vermeyen (ya da seri portu o kadar süre yok olan)
  bir unit **offline** olur, bir kez loglanır ve bundan sonra her turda tek noktayla
  (sırayla) yoklanır; böylece hattı her turda bir yanıt süresi kadar tutar. Yanıt verince
  bütün noktaları yeniden okunur. Bir slave exception'ı (olmayan bir register için `0x02`
  gibi) da yanıttır; böyle bir nokta hata vermeye başladığında (en çok dakikada bir) ve
  yeniden okunduğunda unit'iyle birlikte loglanır. Modbus/TCP master'larının istekleri
  bundan etkilenmez. Her unit'in durumu status'ta (REST API) ve `/metrics`'te yer alır;
  pano yanıt vermeyen unit'leri gösterir, **Modbus unit'i yanıt vermeyi kesti** bildirimleri
  (ve yeniden yanıt vermesi; işaretlenene kadar kapalı) haber verir ve düz MQTT bu durumu
  `<topic>/unit<N>/status`'a retained olarak yayınlayabilir (`online` / `offline`; eşleme
  formunda **Her unit'in durumunu yayınla**; eşleme durduğunda son durumu korur, bu yüzden
  `<topic>/status` ile birlikte okunmalı). İstenirse **Sparkplug B** edge node olarak, her
  Modbus unit'i bir cihaz (`unit1`, …): `bdSeq` ile NBIRTH/NDEATH, `seq` ile DBIRTH/DDATA,
  DCMD ile yazma, NCMD ile rebirth. Offline olan bir unit DDEATH alır ve birth'lerin
  dışında kalır; yeniden yanıt verince yeni okunan değerlerle DBIRTH alır (okunamayan bir
  nokta birth'te eski değeriyle değil null olarak gider). Veri ancak oturumun NBIRTH ve
  DBIRTH'lerinden sonra gider, her metrik okunduğu anla damgalanır ve NaN olarak kalan bir
  değer bir kez gönderilir. `bdSeq` (Int64) yeniden başlatmalardan sonra devam eder
  (`data/sparkplug-bdseq.json`); böylece host, elektrik kesintisinde kopan oturumun
  Will'ini yeni oturumdan ayırabilir. DDATA metrik datatype'larını taşımaya devam eder
  (spesifikasyon yalnızca göndermemeyi öneriyor; eski Tahu host'ları ve basit tüketiciler
  bunlara dayanıyor). İsteğe bağlı bir **primary host ID** ile düğüm o host uygulamasının
  STATE mesajını izler (Sparkplug 3.0 `spBv1.0/STATE/<id>` ya da eski `STATE/<id>`):
  birth'ler yalnızca host online iken gider; host offline olunca düğüm NDEATH gönderir ve
  onu beklemek için yeniden bağlanır. Eşleme başına tek broker vardır (dolaşılacak broker
  listesi yok; yedekli broker'ların önüne konan bir DNS adı ya da sanal IP temel failover
  sağlar) ve host yokken veri saklanmaz (store and forward yok). Bir komut yayınlandığında
  bir kez yazılır: broker'ın yeniden bağlanma, yeniden başlatma ya da config kaydından
  sonra tekrar gönderdiği retained bir `/set`, **Retained /set komutunu her bağlantıdan
  sonra yeniden uygula** işaretli değilse yok sayılır (ve loglanır); retained bir
  Sparkplug NCMD/DCMD her zaman yok sayılır, boş bir mesaj (retained mesajı temizleyen)
  komut değildir ve ser2netweb bağlı değilken yayınlanan bir komut sonradan iletilmez.
- **MQTT komutları (edge modu):** `/set` ve Sparkplug DCMD yazmaları geldikleri sırayla,
  tek tek yapılır ve hatta poll ile Modbus/TCP master'larıyla sırayla erişir;
  `.../set/result` cevapları da bu sırayı korur. Hat için en çok 32 yazma bekler: fazlası
  `error: busy` alır, sırası gelene kadar 10 sn'den uzun bekleyen bir yazma yapılmaz
  (`error: expired: …`). 64 KiB'tan büyük bir `/set` `error: too large: …` alır; 256 KiB'tan
  büyük bir Sparkplug NCMD/DCMD, cihazının nokta sayısından çok metrik taşıyan bir DCMD ve
  64'ten çok metrikli bir NCMD yok sayılır; bir komutun dışarıda bıraktıkları (cihazın
  yazılabilir noktası olmayan metrikler, null'lar) tek satırda, en çok dakikada bir
  loglanır. Son birth'lerden sonraki 2 sn içinde istenen bir rebirth bu süre dolunca
  gönderilir. Broker'ın kendi sınırları (Mosquitto `message_size_limit`) ve ACL'ler ilk
  savunma olmaya devam eder. Cevaplar, `/set` aboneliğiyle uyumlu olarak QoS 1 ile (eşlemenin
  QoS'u daha yüksekse onunla) gider. Bir `/set` JSON da olabilir: `{"value": 25, "id":
  "abc"}` (id isteğe bağlıdır: en çok 64 karakterlik bir metin ya da bir tamsayı); cevabı
  da JSON olur: cihazdan geri okunan değerle `{"id": "abc", "ok": true, "value": 25}`
  (okunamazsa null) ya da `{"id": "abc", "ok": false, "error": "…"}`. Düz bir değer yine
  düz `ok` / `error: …` alır. Bir yazmaya yanıt vermeyen unit `error: no reply from unit N
  within T s` verir. Sparkplug B'de yazılabilir bir noktaya gelen her DCMD'den sonra nokta
  geri okunur ve değişmiş olsun olmasın DDATA ile gönderilir (yazma reddedildiğinde ya da
  slave exception ile yanıt verdiğinde de); böylece host sonucu görür (unit 0'daki ve
  yalnızca yazılan noktalar hiç geri okunmaz). Yanıt vermeyen bir unit için DDATA
  gönderilmez; 3 okuma üst üste yanıt vermezse offline olur (DDEATH). Bir nokta MQTT'nin ona yazabileceği
  değerleri sınırlayabilir (isteğe bağlı, nokta JSON'unda): `"min"` ve `"max"` (noktanın
  kendi biriminde, yayınlandığı gibi) ve `"allowed": [0, 1, 2]` (yalnızca açılabilen bir
  coil için `[true]`); bunların dışındaki bir değer hatta ulaşmadan reddedilir (`error:
  3000 is outside the range 0..1500 of 'setpoint'`). Bu sınırlar Modbus/TCP master'larını
  kapsamaz; v2.8 bir düğüm (onun yaptığı bir küme düzenlemesi) ya da sürüm düşürme onları
  atar. `"poll": false` yazılabilir bir noktayı, okunamayan bir komut register'ı için
  yalnızca yazılan bir nokta yapar: hiç okunmaz, yazıldıktan sonra geri okunmaz. Tamsayı
  tipleri ondalıklı bir değeri yuvarlar (eşitlikte çifte: `12.5` → 12) ve cevap yine `ok`
  olur; yazmanın log satırı yazılan ham değeri gösterir (`raw value 12`). **Darbeler
  (pulse):** `"pulse_ms": 500` (50–600000) verilen yazılabilir bir coil, MQTT onu açtıktan o
  kadar süre sonra kendi isteğiyle yeniden kapatılır; bu istek hatta sırasını bekler (poll
  ve master'lar bu arada sürer). Darbe sırasında duran bir eşleme, portu kapatmadan önce
  hemen false yazar; false yazılamazsa log coil'in hâlâ AÇIK olabileceğini söyler.
  **Güvenli çıkışlar:** `"safe_value"` ve `"safe_after_s"` (1–86400) verilen yazılabilir bir
  noktaya, broker bağlantısı (primary host'lu bir Sparkplug B düğümünde o host'un STATE'i)
  o kadar saniye yok olunca bu değer yazılır; eşleme başladıktan sonra hiç gelmezse de
  (kesinti ilk kopuştan sayılır ve bağlantı 10 sn boyunca, ya da daha kısaysa noktalarının
  en uzun `safe_after_s` süresi boyunca, ayakta kalınca biter; istemciyi kabul edip yeniden düşüren bir
  broker baştan sona yok sayılır).
  Kesinti başına bir kez, yazma kuyruğu üzerinden ve noktanın sınırları içinde yazılır;
  unit yanıt vermezse 10 sn'de bir yeniden denenir. Loga yazılır, panoda ve durumda
  (`safe`) görünür, işaretlenmişse *Güvenli değerler yazıldı* bildirimi gönderilir; salt
  okunur bir eşleme hiçbir zaman yazmaz. Bu ayarlar yoksa ser2netweb kendiliğinden güvenli
  bir değer yazmaz; kendisi durmuşken ya da elektriği yokken de yazamaz.
  Bunun için heartbeat kullanın: host birkaç saniyede bir `/set` (ya da DCMD) ile bir
  holding register'a artan bir sayaç yazar, PLC'nin kendi mantığı (bir watchdog
  zamanlayıcısı) sayaç değişmez olunca çıkışları güvenli duruma alır. Cihazın kendi
  iletişim kaybı timeout'u tek başına yetmez, çünkü ser2netweb'in poll'u cihazla konuşmayı
  sürdürür. İkisinin ayrıntıları: [docs/MODBUS-MQTT.md](../MODBUS-MQTT.md). Eşlemeyi durdurmak (onu değiştiren bir kayıt, yeniden başlatma ya da
  içe aktarma da) MQTT bağlantısı kapanmadan önce her yazmayı cevaplar: hattaki yazma
  bitebilir (en çok 2 sn; bitmezse `error: cancelled: mapping stopped (sent, outcome
  unknown)` ya da `(not sent)`), bekleyenler `error: cancelled: mapping stopped`, bu
  sırada gelen bir komut `error: mapping stopped` alır; yapılmayan yazmalar loglanır.
- **Modbus noktaları (edge modu):** her nokta, eşleme formundaki noktalar JSON'unda
  `{"name", "unit", "fn", "address", "dtype", "scale", …}` olarak yazılır; **Noktaları
  alanlarla düzenle** ile her nokta için bir alan kutusu da kullanılabilir (formun kaydettiği
  yine JSON'dur; alanı olmayan anahtarlar, örneğin `"min"`, korunur). Tipler: `uint16`/`int16`
  (bir register), `uint32`/`int32`/`float32` (iki), `int64`/`uint64`/`float64` (dört, FC16
  ile yazılır), register cinsinden `"length"` değeriyle `"string"` (register başına iki
  karakter; ilk NUL'da biter, sondaki boşluklar atılır) ve `"bool"`: coil ya da discrete
  input, veya `"bit": 0–15` ile bir holding ya da input register'ın tek biti; string'ler ve
  register bitleri salt okunurdur. `"word_order"` cihazın değerin baytlarını register'lara
  nasıl dizdiğini söyler, okuma ve yazmada geçerlidir: `"ABCD"` (varsayılan, önce yüksek
  register), `"CDAB"` (önce düşük register; 32-bit sayaçlarda sık görülen "word swap"),
  `"BADC"` (her register'ın baytları yer değiştirmiş) ya da `"DCBA"`; bir string'in
  karakterleri önce yüksek baytta (`"ABCD"`) ya da önce düşük baytta (`"BADC"`) olur.
  Sparkplug B bunları Int64, UInt64, Double, String ve Boolean olarak gönderir (diğer
  tiplerin veri tipleri değişmez). Değerler eşleme düzenlenirken denetlenir (form, REST API,
  içe aktarma, küme düzenlemesi): `"unit": "1"` ve `"scale": "0.1"` sayı, `"writable":
  "false"` false sayılır; kullanılamayanlar (sayı olmayan bir scale, formda `"adress"` gibi
  yanlış yazılmış bir anahtar) noktanın adını veren bir mesajla reddedilir; form geçersiz
  JSON'un nerede bozulduğunu (satır ve sütun) söyler ve yazılanı korur. 2.9'da eklenen
  anahtarlar (`word_order`, `bit`, `length`, `min`, `max`, `allowed`, `poll`) yalnızca doğru
  tipte alınır; gateway'in kullanamadığı kayıtlı bir değer (elle düzenleme) yok sayılır,
  yerine varsayılan kullanılır ve açılışta eşlemenin log'una bir uyarı yazılır. **Komşu noktaları
  tek istekle oku** (varsayılan kapalı), bir birimin aynı fonksiyondaki yakın noktalarını
  tek istekle okur (en çok 125 register ya da 2000 coil, arada verilen sayıda kullanılmayan
  register olabilir): 9600 baud'da 100 nokta okuma başına birkaç saniye yerine saniyenin bir
  bölümünde okunur. Slave'in reddettiği bir blok (exception 02 ya da 03) o andan itibaren
  nokta nokta okunur (bir kez loglanır), yanıtsız kalan bir blok ise içindeki her nokta için
  yanıt yok sayılır. Düzenleme formundaki **Bu noktaları şimdi oku**, noktaları yazıldığı gibi
  (kaydetmeden) çalışan ağ geçidi üzerinden okur ve değerlerini gösterir; status (REST API)
  her noktanın son değerini, ne zaman okunduğunu ve son okumanın neden başarısız olduğunu
  listeler. **Birim yönlendirme** (Modbus ağ geçitleri, isteğe bağlı): `255=1, 0=1`,
  master'ın unit 255 ve unit 0 isteklerini RTU unit 1'e gönderir ve master'ın gönderdiği id
  ile yanıtlar (birçok master ağ geçidinin arkasındaki cihazı 255 ya da 0 ile adresler).
  Retry eklenmez: yanıt vermeyi kesen bir birim döngü başına bir kez okunur (yukarıya
  bakın). v2.8 bir düğüm (ya da oradan yapılan bir küme düzenlemesi) veya sürüm düşürme
  `word_order`, `bit`, `length`, `"poll": false` (yalnızca yazılan nokta orada yeniden
  okunur), blok okuma ve birim yönlendirme ayarlarını atar; o sürümlerde yeni tiplerin
  okunması hata verir. Bütün topic'ler, payload'lar, yazmalar ve Sparkplug B metrikleri
  tablolar halinde, bir REST API örneğiyle (İngilizce):
  [`docs/MODBUS-MQTT.md`](../MODBUS-MQTT.md).
- **MQTT yayınlama (opsiyonel):** seri satırlarını eşleme başına bir MQTT broker'ına
  yayınlar (host/port/topic/QoS/TLS/kimlik), retained birth/death durumuyla:
  `<topic>/status` broker'a her bağlanışta (yeniden bağlanınca da) `online`, eşleme
  durunca ya da broker bağlantıyı kaybedince (Last-Will) `offline` olur. Client ID boşsa
  broker yeni bağlantıyı kopan eskisiyle eşleştiremez ve eskisinin Will'ini yeni
  `online`'dan sonra yayınlayabilir (30 s'lik keepalive'ın 1,5 katına kadar bekler); bu
  yüzden `online` her bağlantıdan 50 s sonra bir kez daha gönderilir. Bağlantı her
  değiştiğinde loglanır (bağlanıyor, bağlandı, broker'ın verdiği nedenle reddedildi,
  hatasıyla bağlanamıyor — DNS, yanıt yok, TLS sertifikası — ve koptu; her sorun, değişene
  kadar bir kez); broker'ın reddettiği abonelikler ve bir topic'e ilk başarısız yayın da
  loglanır. Eşlemenin durumu (REST API'de `mqtt`: durum, broker, ne zamandan beri, hata,
  teslim edilemeyen mesajlar) ve `/metrics` bunu taşır; pano nedeniyle birlikte
  **⚠ MQTT: … ile bağlantı yok** gösterir. `+` ya da `#` içeren bir base topic (hiçbir mesaj
  ona yayınlanamaz) eşlemenin MQTT'sini kapalı tutar ve loglanır. Düzenlemeler (eşleme
  formu, REST API, içe aktarma, bir küme düğümünün kaydı) böyle bir base topic'i, düz
  biçimde `+`, `#` ya da null karakter içeren bir nokta adını (`/` sorun değil) ve topic'i
  eşlemede zaten kullanılan bir noktayı reddeder: `status`, unit durumları açıkken
  `unit<N>/status` ya da başka bir noktanın `<nokta>/set` veya `/set/result` topic'i. Aynı
  broker'daki (host:port) iki etkin eşleme açık bir client ID'yi (broker her ID için tek
  bağlantı tutar), bir Sparkplug B grup ve edge düğüm ID'sini ya da bir komut topic'ini —
  ikisinin de alacağı bir `/set`'i (ya da bir seri eşlemenin `<topic>/tx`'ini) ya da
  birinin verisini yayınladığı, diğerinin komut aldığı bir topic'i — paylaşamaz. Yalnızca aynı topic'lere yayın yapan eşlemelere (ortak
  bir base topic; `<topic>/status` o zaman en son bağlananı gösterir) izin verilir, eşleme
  başlarken log'una bir uyarı yazılır. Böyle bir çakışması zaten olan bir config.json
  yüklenmeye ve çalışmaya devam eder: açılış ve eşlemenin her başlatılışı bunu loglar,
  iki eşlemeden birinin düzenlemesi ise çakışmayı gidermeli (ya da birini kapatmalı); etkin
  bir eşlemeyle çakışacak kapalı bir eşlemeyi başlatmak (Başlat, toplu başlatma, REST API,
  bir küme düğümü) paylaşılan bir seri porttaki gibi nedeniyle reddedilir. İki
  ayrı ser2netweb kurulumu birbirinin eşlemelerini göremez: her birine kendi topic'lerini ve
  client ID'lerini ver. **TLS**'te broker'ın
  sertifikası sistemin güvendiği bir CA'ya — **CA sertifika dosyası** (PEM ya da DER)
  verilmişse yalnızca o dosyadaki bir CA'ya — bağlanmalı ve broker'ın host adını (DNS adı
  ya da IP adresi) taşımalı; **Broker'ın host adını doğrula** kapalıyken host adını
  taşımayan bir sertifika da kabul edilir (yine de güvenilen bir CA'dan gelmeli). CA
  dosyasındaki her sertifikaya olduğu gibi güvenilir: bir ara CA ya da self-signed bir
  broker'ın kendi sertifikası yeter. Bir
  **istemci sertifikası** (PEM; anahtarı ayrı dosyada ya da aynı dosyada, şifreli anahtar
  **parolasıyla**) sertifika isteyen broker'a sunulur (karşılıklı TLS, ör. AWS IoT Core);
  form kayıtlı anahtar parolasını hiç göstermez (boş bırakılan alan onu korur, *Kayıtlı
  parolayı sil* siler).
  Eşleme formu ve REST API kullanılamayan dosyaları reddeder; içe aktarma böyle bir eşlemeyi
  uyarıyla alır, dosyaları kaybolan bir eşleme ise yüklenmeye devam eder ve MQTT'siz çalışır
  (loglanır, panoda görünür) — asla düz metinle bağlanmaz. Göreli bir yol, bir eşlemenin TLS
  dosyalarında olduğu gibi veri klasöründeki bir dosyayı gösterir. Docker'da dosyaları `/data`
  altına koy (ör. `/data/certs/`); Windows servisi bunları okuyabilmeli. Broker'a
  ulaşılamadığı sürece QoS 0 mesajlar kaybolur (teslim edilemeyen olarak sayılır); QoS
  1/2'de eşleme başına en çok 10 000 mesaj bekler ve yeniden bağlanınca gönderilir — bunun
  ötesinde en yeniler atılır (sayılır, kesinti başına bir kez loglanır) — periyodik okunan
  Modbus değerlerinde ise her noktanın yalnızca son değeri tutulur (kesintiden sonra eski
  okumalar art arda gönderilmez). Bir eşlemeyi durdurmak ya da yeniden başlatmak,
  broker'ın son mesajı (`offline` ya da Sparkplug NDEATH) almasını en çok 3 s bekler
  (ötesinde aynısını Last-Will söyler); bu sırada diğer eşlemeler ve arayüz beklemez.
  **MQTT sürümü** (`mqtt.protocol`) varsayılan olarak 3.1.1'dir; **5** seçilince bağlantı
  MQTT 5 konuşur (paho-mqtt 1.6 ve 2.x): **Temiz başlangıç** (varsayılan açık; kapalıyken,
  bir istemci kimliği ve **oturum süresi** ile broker abonelikleri saklar ve bağlantı
  yokken gelen QoS 1 komutlarını sonradan teslim eder — tam olarak bunu istemiyorsanız
  açık bırakın), **retained verinin ileti süresi** (varsayılan kapalı: broker retained bir
  satırı ya da değeri yayınlandıktan o kadar süre sonra artık vermez) ve broker'ın reason
  code'ları log'da ve durumda (`reason_code`: bağlantıyı neden reddettiği ya da bitirdiği;
  `rejected`: reddettiği yayınlar, paho-mqtt 2.x ile). MQTT 5 üzerinde Sparkplug B,
  spesifikasyonunun istediği gibi her zaman temiz başlangıçla ve oturumsuz bağlanır.
  **Verileri retained yayınla** (düz biçim) seri satırları ve periyodik okunan Modbus
  değerlerini retained yayınlar; böylece sonradan bağlanan bir abone (Home Assistant,
  Node-RED, Telegraf) bir sonraki okumayı ya da satırı beklemeden son değeri hemen alır
  (Sparkplug B veriyi hiç retain etmez, komut sonuçları retain edilmez; retained bir değeri
  silmek için topic'ine boş bir retained mesaj yayınla). Modbus değerleri varsayılan olarak
  düz metindir; **Değer biçimi: JSON** `{"value": 21.5, "ts": 1731400000123, "quality":
  "good"}` yayınlar (`ts`: okunduğu an, epoch'tan beri ms; bit `true` / `false`, NaN okuma
  `null`) ve okuması başarısız olan ya da unit'i yanıt vermeyi kesen bir nokta için, yeniden
  okunana kadar bir kez `{"value": null, …, "quality": "bad"}` gönderir. İstemci MQTT 3.1.1
  konuşur. `paho-mqtt` gerektirir (opsiyonel; yoksa köprü normal çalışır). Bir satır
  **LF**'de (varsayılan; önündeki CR satıra dahil edilmez), **CR**'de (kayıtlarını CR ile
  bitiren terazi, analizör
  gibi cihazlar; yanındaki LF dahil edilmez) ya da **CR ya da LF**'de biter
  (`mqtt.line_end`); 64 KiB boyunca satır sonu gelmezse en eski baytlar atılır ve log bunu
  bir kez söyler. **`<topic>/tx` mesajlarını cihaza yaz** (`mqtt.tx_enabled`, varsayılan
  kapalı) her mesajı olduğu gibi, TCP istemcilerinin gönderdikleri arasında tek parça halinde
  seri porta yazar ve `<topic>/tx/result`'a yanıt verir (`ok` / `error: …`: salt okunur, çok
  uzun, 64 KiB beklerken meşgul, port açık değil); retained mesaj hiçbir zaman yazılmaz. Bir
  **sorgu dizesi** (`options.poll_string`, `\r \n \t \\ \xHH` ile) port açıkken ve bağlı
  TCP istemcisi yokken (ya da **Bir TCP istemcisi bağlıyken de** ile her zaman) her **okuma
  aralığında** (*Okuma aralığı (sn)*) gönderilir; böylece yalnızca sorguya yanıt veren bir cihaz, TCP bağlantısını
  tutan harici bir poller olmadan MQTT'ye, bir trace'e ya da bir UDP hedefine ulaşır.

### Web arayüzü

- **Onlarca eşleme:** tek ekrandan ekle/düzenle/sil/başlat/durdur, canlı durum; arama,
  durum filtresi, sıralama ve seçili eşlemeleri toplu başlat/durdur/yeniden başlat
  (*Gösterilenlerin hepsini seç*; toplu işlem yalnızca filtrenin gösterdiği işaretli
  satırlara uygulanır ve önce sorar). Arama büyük/küçük harfe ve aksanlara bakmaz, Türkçe
  İ/ı da buna dahil (`istanbul` *İSTANBUL DEPO*'yu, `corlu` *Çorlu*'yu bulur); adlar,
  içlerindeki sayılar sayı olarak ele alınarak sıralanır (*Hat 2*, *Hat 10*'dan önce
  gelir; algılanan portlarda da COM2, COM10'dan önce). Tablo yalnızca gösterdiği şey
  değiştiğinde yeniden
  çizilir: yeni bayt sayıları yalnızca kendi hücrelerini günceller, bağlantı süreleri
  tarayıcıda sayılır, arka plandaki sekme yenilenmez; böylece titreme olmaz, seçim, ipucu
  ya da tıklama kaybolmaz. Çizim, köprüleri yürüten olay döngüsünün dışında yapılır.
  Gelen / Giden B / KB / MB / GB olarak gösterilir (kesin sayılar REST API'de ve
  `/metrics`'te).
- **Değişiklik geçmişi:** yapılandırmanın sürümleri; ne zaman, kimin, neyi değiştirdiğiyle
  birlikte. Herhangi iki sürüm (ya da bir sürümle şu an çalışan) arasındaki farklar eşleme,
  CAN hattı ve ayar bölümü başına, gizli bilgiler maskelenmiş olarak; bir eşleme ya da CAN
  hattı bir sürümden canlı değişiklik olarak geri yüklenir
  ([Değişiklik geçmişi](#değişiklik-geçmişi)).
- **Türkçe / İngilizce arayüz:** üst menüdeki **TR / EN** ile seçilir (tarayıcıda hatırlanır);
  seçilmemişse tarayıcının dili ya da admin'in **Ayarlar → Web arayüzü erişimi**'nde seçtiği
  varsayılan dil.
  Bildirimler varsayılan dille gider; log'lar, audit log ve REST API İngilizce kalır.

### Gözlemlenebilirlik ve trace

- **Prometheus, Grafana ve merkezi Syslog (RFC 5424):** içe aktarmaya hazır Grafana panosu
  (`packaging/monitoring/grafana-dashboard.json`), Prometheus uyarı kuralları ve tarama
  şablonu ile denetim kayıtları, uyarılar ve servis günlükleri için dahili RFC 5424 Syslog
  akışı (UDP / TCP / TLS 1.2+, **Ayarlar → Syslog (RFC 5424)**) — ayrıntılar için bkz.
  [İzleme & Syslog](../MONITORING.md).
- **Gözlemlenebilirlik:** per-mapping trafik trace (hex/timestamp, döner dosyalar,
  arayüzden indirilir), Prometheus `/metrics`, denetim kaydı ekranı, canlı log görüntüleyici,
  **tarayıcı-içi seri konsol** (xterm.js, WebSocket — trafiği izle veya cihaza yaz) ve
  iki yönlü, zaman damgalı **canlı hex görünümü**. Panodaki **Gelen / Giden** sayaçları
  (`/api/v1/status`'ta `bytes_in` / `bytes_out`, `/metrics`'te
  `ser2net_mapping_bytes_in_total` / `ser2net_mapping_bytes_out_total`) seri cihazdan
  okunan ve cihaza yazılan baytlardır; cihazı kaç istemci paylaşırsa paylaşsın bir kez
  sayılır (serial↔serial: A → B / B → A). Ağdan gelip cihaza yazılamayan veri (port açık
  değilken ya da bir UDP datagram'ı kuyruğu dolu bulduğunda) atılmış sayılır
  (`bytes_dropped`, `ser2net_mapping_bytes_dropped_total`), panoda işaretlenir ve loglanır.
- **Trafik geçmişi** (3.6.0): her eşleme ve CAN hattı kimin ne zaman ve nereden bağlandığını,
  cihaza neyin gidip geri geldiğini ve hatta ne olduğunu, hat başına bir boyuta kadar,
  özet zinciriyle döngüsel bir depoda tutar; süzgeçli, canlı izlemeli ve Modbus çözen bir
  Geçmiş sekmesi; metin, CSV, JSON Lines, pcapng, CAN kayıt biçimleri ya da ham arşiv olarak
  indirme ([Trafik geçmişi](#trafik-geçmişi)); geçmişin bir klasöre, SFTP, FTPS, SMB, WebDAV ya
  da S3 uyumlu depolamaya dosya dosya gönderilmesi ve şifrelenmiş yapılandırma yedekleri
  ([Arşiv hedefleri](#arşiv-hedefleri)).
- **Konsol komutları ve diziler** (3.6.0): kayıtlı komutlar (ortak, eşlemeye özel, hesaba
  özel), bekleme, doğrulama, hız ayarı, yankı denetimi ve parametreler içeren adım adım
  diziler; sunucuda bir ya da birçok eşlemede, her birinin kendi değerleriyle (tablo ya da
  CSV) çalışır, çalışırken portu tek başına tutar, döküm tutar; XMODEM / YMODEM ile dosya
  gönderme; hepsi REST API'de de ([ayrıntı](#konsol-komutları-ve-diziler)).

### Bildirimler

- **Bildirimler:** webhook (JSON, Slack, Microsoft Teams, Discord, Telegram) ve/veya e-posta
  (SMTP). Varsayılan olarak açık olanlar: cihaz koptuğunda/geri geldiğinde, eşleme
  başlamadığında, dışa bağlanan bir eşleme uzak sunucusunu kaybettiğinde/yeniden
  bulduğunda. Ayarlar'da istenirse işaretlenenler: istemci bağlanıp düştüğünde, hatalı
  girişte, veri diski neredeyse dolduğunda (trace'lerin beklediği boş alanın altına inince;
  all.log her durumda uyarır), **cihazdan veri gelmemesi** (eşlemenin seçeneklerindeki
  *Veri yok alarmı*: port açık ama cihaz o kadar saniyedir hiçbir şey göndermedi ya da
  yalnızca sorulunca konuşan bir cihaz için kendisine gönderilen yanıtsız kaldı; panoda,
  eşlemenin log'unda ve `/metrics`'te de görünür, cihazın son baytının zamanı
  `ser2net_mapping_last_rx_timestamp_seconds` ile birlikte) ve yeniden veri gelmesi, **küme
  düğümünün çevrimdışı olması** (sesi gelen bir düğümün 20 sn boyunca duyulmaması ya da
  yapılandırılmış bir eşin bir dakika arayla iki isteğe yanıt vermemesi) ve geri gelmesi,
  **ser2netweb'in başlaması** (bir açılıştan 15 sn sonra: hangi eşlemelerin çalıştığı ve önceki
  çalışmayı event loop watchdog'unun sonlandırıp sonlandırmadığı) ve bir gateway'in periyodik
  okuduğu bir **Modbus unit'inin yanıt vermeyi kesmesi** (3 okuma üst üste hiçbir noktasına
  yanıt vermemesi) ve yeniden yanıt vermesi, **süresi dolmak üzere olan bir TLS
  sertifikası** (yönetim arayüzününki ve etkin her TLS eşlemesininki, günde bir kez okunur:
  30, 7 ve 1 günden az kaldığında birer mesaj, süresi dolduğunda bir mesaj daha — sertifika
  ve eşik ve kanal başına bir kez, yeniden başlatmalardan sonra da: mesajın ulaşmadığı bir
  kanal (örneğin çalışmayan bir posta sunucusu) onu ertesi günkü denetimde alır, yalnızca o
  kanal; eşlemesi bir süre devre dışı kalan ya da yönetim arayüzünün TLS'i kapatılan bir
  sertifika yeniden bildirilmez; yenilenen sertifika baştan başlar), ser2netweb çalışırken **sistem saatinin değiştirilmesi** (bkz. *Saat
  senkronizasyonu*) ve **güvenli değerlerin yazılması** (bir gateway noktalarına
  `safe_value` değerini yazdı: broker ya da Sparkplug primary host, `safe_after_s` süresince
  yoktu), **yeni bir ser2netweb sürümü** (her sürüm için bir kez), **ser2netweb güncellendi**
  (daha yeni bir sürümün ilk açılışı), **güncelleme başarısız** (bkz. *Güncellemeler*),
  **trafik içeriği eşleşti** (bir eşlemenin içerik kuralları: cihazın gönderdiklerinde ya da
  ona gönderilenlerde bir metin, düzenli ifade ya da hex baytlar, kısa bir alıntıyla; bkz.
  [Trafik içeriği uyarıları](#trafik-içeriği-uyarıları)) ve **içerik kuralı kapatıldı**
  (düzenli ifadesi çok uzun sürdü).
  Tekrarlar bastırılır, test mesajı gönderilebilir. Bu olaylar gönderilsin ya da gönderilmesin all.log'a yazılır.
  Genel URL ayarlıysa (Ayarlar → Reverse proxy) her mesaj onunla biter, JSON biçiminde de
  bir `url` alanı olur. İstemci olayları istemcinin IP adresini, hatalı giriş hesap adını
  (ya da `(unknown user)`) ve IP adresini gönderir; *Kişisel verileri gönderme* seçeneği
  adresleri yalnızca ağlarıyla (`10.0.5.x`, IPv6 /48) gönderir, hesap adlarını ve trafik
  alıntılarını hiç göndermez; e-posta her alıcıya ayrı da gönderilebilir. Mesajlar *Web arayüzü erişimi*
  altında seçilen varsayılan dilde yazılır (o ayar tarayıcının dili iken İngilizce). SMTP kullanıcı adı ve parolasında ya da webhook
  adresinde Türkçe (ASCII dışı) harfler olabilir: kimlik bilgileri UTF-8 olarak (SMTP AUTH
  PLAIN / LOGIN / CRAM-MD5), adres IDNA ve yüzde kodlamasıyla gönderilir.

### Güvenlik ve hesaplar

- **Güvenlik:** parola (ilk erişimde belirlenir, scrypt), yerel hesap başına isteğe bağlı
  iki adımlı giriş (doğrulama uygulamasından TOTP kodu), CSRF, imzalı-çerez oturum,
  login oran sınırı, sıkı güvenlik başlıkları; oturumlar çıkışta, parola değişince, kullanıcı
  bazında ya da herkes için (Ayarlar) kapanır, unutulan parola `ser2netweb --set-password` ile
  sıfırlanır (bkz. Güvenlik).
  Güvenilir ağlar için giriş zorunluluğu **Ayarlar → Web arayüzü erişimi**'nden kapatılabilir
  (ziyaretçiler seçilen rolle parolasız kullanır; bkz. Güvenlik).
- **Çok-kullanıcı / RBAC:** `admin` / `operator` / `viewer` rolleri — viewer salt-okunurdur
  ve cihazların gönderdiklerini izler; operator eşlemeleri yönetir, cihazlara gönderilenleri
  de görür (hex görünümü, trace dosyaları: cihaz isteminde yazılan bir parola da buraya
  düşer); admin her şey + kullanıcı yönetimi. Tek-parola kurulumları otomatik olarak bir
  `admin` kullanıcısına geçer.
- **LDAP / Active Directory auth (opsiyonel):** kullanıcılar dizine bind ederek doğrulanır;
  LDAP grup üyeliği role eşlenir. Yerel hesaplarla birlikte çalışır; `ldap3` gerektirir.
  LDAPS / StartTLS'te sunucunun sertifikası denetlenir (sistemin CA'ları ya da kendi CA
  dosyanız). Active Directory ve OpenLDAP kurulumu (İngilizce): [`docs/SSO.md`](../SSO.md).
- **OIDC tek-oturum (SSO, opsiyonel):** Keycloak/Entra ID/Google/Okta ile PKCE'li
  authorization-code akışı; id_token doğrulanır (imza/iss/aud/exp/nonce), claim→rol eşlenir.
  `authlib` gerektirir. Keycloak, Entra ID ve Google ayarları, `all.log`'da nelere
  bakılacağı (İngilizce): [`docs/SSO.md`](../SSO.md).

### REST API ve LAN cluster

- **REST API:** otomasyon için JSON API (`/api/v1`) — eşleme CRUD, başlat/durdur/yeniden,
  durum ve portlar; **bearer-token** kimlik doğrulama (rol seçilebilir — `viewer`
  salt-okunur); OpenAPI 3.0 (`/api/v1/openapi.json`). Token, Ayarlar'dan üretilir. Bir
  değişiklik varsayılan olarak kaydedilene kadar canlıdır (`/live-changes`,
  `.../save-default`, `.../revert`).
- **LAN cluster (filo yönetimi):** aynı ağdaki düğümler birbirini **otomatik bulur**
  (imzalı UDP broadcast — mDNS yok) ve bir düğüm **tüm düğümlerin eşlemelerini tek
  tabloda** gösterir; her satır hangi bilgisayara ait olduğunu (ad + IP) ve her düğümün
  **sağlığını** (uptime · sürüm · çalışan/toplam) belirtir. Operatörler bu ekrandan
  başka bir host'un eşlemelerini **uzaktan başlat/durdur/yeniden başlat ve düzenle** edebilir.
  Broadcast'in ulaşmadığı yönlendirilmiş/L3 ağlar için **manuel peer** (host:port)
  eklenebilir. Güven = her düğümde **aynı paylaşılan anahtar** (Türkçe harfler dahil her
  karakter olabilir; kullanılmadan önce Unicode NFKC ile normalleştirilir, başka bir sistemde
  yazılan ya da yapıştırılan aynı anahtar da eşleşir); varsayılan kapalı, Ayarlar → LAN
  cluster'dan açılır. Düğümler arasındaki istekler anahtarı taşımak yerine onunla
  **imzalanır** (anahtarın kendisini yalnızca 2.8.0 ya da daha eski sürümle çalışan düğümler
  alır; bkz. Güvenlik → LAN cluster). Eşlere her zaman doğrudan bağlanılır, hiçbir zaman HTTP
  proxy üzerinden bağlanılmaz (`HTTP(S)_PROXY` / `ALL_PROXY` yalnızca webhook ve SSO için
  geçerlidir). Bir eşin canlı değişiklikleri (3.4.0 ve sonrası) etiketlerle, canlı sildikleri
  gri satırlarla, **Varsayılan olarak kaydet** ve **Varsayılana dön** düğmeleriyle görünür.

### CAN

- **CAN hatları:** ağa açılan USB-CAN adaptörleri (Linux'ta SocketCAN, Windows'ta Kvaser
  CANlib): canlı trace, kimlikler, gönderme politikası ve kilitlerle gönderme, teşhis, bit
  zamanlaması, sürücü testleri, DBC sinyalleri, rest-bus simülasyonu, alarmlar, MQTT,
  kayıtlar (tetikleyiciyle yakalama, kara kutu, sürekli iz kaydı), kayıt dosyalarını
  yeniden oynatma ve seri + CAN zaman çizelgesi;
  python-can arayüzü ve vcan / Kvaser köprüleriyle `ser2netweb-can` istemcisi (MIT);
  socketcand, SLCAN, cannelloni ve pcapng servisleri; adaptörü USB/IP ile ödünç verme.
  Aşağıda *CAN hatları* ve [`docs/CAN.md`](../CAN.md).

### Paketler ve platformlar

- **Dağıtım:** resmi **Docker** imajı + `docker-compose`; **systemd** birimi;
  Linux+Windows × Python 3.10–3.15 **CI** (GitHub Actions).
- **Tamamen offline:** gerekli bağımlılıklar wheel olarak birlikte gelir, internet gerekmez
  (isteğe bağlı olanlar için *Offline kurulum*'a bakın; standalone binary hepsini içerir).

---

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
  ([CONTRIBUTING → Python sürümleri](../../CONTRIBUTING.md#python-sürümleri)).
- Linux'ta seri portu **açmak** için kullanıcının seri cihazların grubunda olması gerekir
  (port **listelemek** için ayrıcalık gerekmez). Bu grup Debian, Ubuntu, Raspberry Pi OS,
  Fedora, RHEL ve openSUSE'de `dialout`, Arch, Manjaro ve EndeavourOS'ta ise `uucp`'dir (bu
  dağıtımlarda `dialout` grubu yoktur); hangisi olduğunu cihaz söyler:
  `stat -L -c %G /dev/ttyUSB0`.
  ```bash
  sudo usermod -aG "$(stat -L -c %G /dev/ttyUSB0)" "$USER"   # ardından oturumu kapatıp aç
  ```
  Açılmayan bir port, kaybolan bir cihaz, Raspberry Pi UART'ı:
  [`docs/LINUX-SERIAL.md`](../LINUX-SERIAL.md) (İngilizce).
- Windows'ta COM portları için ek yetki gerekmez.
- (Opsiyonel) self-signed yönetim sertifikası üretmek için `cryptography`
  (`requirements/optional.txt`); yoksa varsa `openssl` komutu kullanılır.

---

## Kurulum & Çalıştırma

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

### Standalone binary (başka hiçbir şey kurmak gerekmez)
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
onunla kuran `ser2netweb-install.sh` (bkz. *Servis olarak çalıştırma*), Linux binary'lerinin
`.deb` / `.rpm` paketleri (bkz. *Linux paketleri*), PyPI paketinin wheel ve sdist dosyaları ve
güncelleme kontrolünün okuduğu `update-manifest.json` (bkz. *Güncellemeler*) yayımlanır;
binary'ler, paketler ve manifesto GitHub'ın derleme kaynağı imzasıyla (build provenance)
doğrulanabilir: `sha256sum -c SHA256SUMS --ignore-missing`,
`gh attestation verify ser2netweb-linux-x64 -R haliskilic/ser2netweb`. Windows exe'si **henüz
imzalanmıyor** (bir imzalama servisi tanımlanınca imzalanacak —
[`docs/maintainers/SIGNING.md`](../maintainers/SIGNING.md)); bu yüzden ilk çalıştırmada SmartScreen uyarabilir.
Windows'ta `Get-FileHash` ile `SHA256SUMS`'a karşı ve `gh attestation verify` ile
doğrulayın, sonra *Ek bilgi → Yine de çalıştır* ([`docs/WINDOWS.md`](../WINDOWS.md)).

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
- Windows: `pwsh tools\build_standalone_windows.ps1` (sürümlerde çalışan derleme: sabitlenmiş
  python-build-standalone yorumlayıcısı, hash kilitli paketler, lisans metinleri ve SBOM) ya
  da kendi Python 3.12'nizle
  `pip install --require-hashes --only-binary=:all: -r requirements/lock.txt -r requirements/build.txt && pyinstaller packaging/pyinstaller/ser2netweb.spec`
  (spec, `--licenses` metnini o ortamdan kendisi yazar)
- Linux (eski dağıtımlarda da çalışsın diye eski glibc'li bir konteynerde):
  `docker run --rm -v "$PWD:/src" -w /src almalinux:8 bash tools/build/build_standalone_linux.sh`

İlk çalıştırmada:
1. **Konsolda** arayüzün hangi IP'den erişileceği sorulur (makine IP'leri; IPv4, IPv6 ya
   da ikisi için tüm arayüzler; veya custom) ve port (varsayılan 8080). Başsız/servis
   ortamında güvenli varsayılan **127.0.0.1**.
2. Tarayıcıda açılan adrese gidin; **ilk ekranda admin parolasını belirleyin**. Sayfayı
   makinenin IP adresiyle ya da `localhost` ile açın: başka bir host adıyla (reverse proxy,
   Docker host'unun adı) gelindiğinde kurulum sayfası ayrıca `data/setup-code.txt`
   içindeki tek kullanımlık kodu ister; böylece başka bir web sayfası yeni bir kurulumu ele
   geçiremez (DNS rebinding). Tarayıcı yoksa: `ser2netweb --set-password admin` (bkz. Güvenlik).
3. Panodan **+ Eşleme ekle** ile COM/tty seçip IP:port'a eşleyin.

Bind IP'yi sonradan değiştirmek:
```bash
python3 ser2netweb.py --reconfigure
```

### Windows paket yöneticileri (winget, Scoop, Chocolatey)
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
([`docs/WINDOWS.md`](../WINDOWS.md#winget-scoop-and-chocolatey)).

### Linux paketleri (.deb / .rpm)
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
dizini `/var/lib/ser2netweb`'i (0700), lisans metinlerini ve bu rehberi de (`REHBER.md`,
İngilizcesi `GUIDE.md`) `/usr/share/doc/ser2netweb` altına kurar. Kurulum servisi ne
etkinleştirir ne başlatır; bunu
`sudo systemctl enable --now ser2netweb` yapar, web arayüzü de o zaman `127.0.0.1:8080`'de
dinler (ağ için: `sudo systemctl edit ser2netweb`, bkz. *Servis olarak çalıştırma*).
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
`gh attestation verify ser2netweb_X.Y.Z_amd64.deb -R haliskilic/ser2netweb` nerede
derlendiğini denetler. Paket 2.9.x kurulumunu (`ser2net.service`, `/var/lib/ser2net`) taşımaz;
bunu `ser2netweb-install.sh` yapar (*Servis olarak çalıştırma* altında *2.9.x'ten
yükseltme*). `ser2netweb-install.sh` ile kurulmuş bir binary'nin unit'i
`/etc/systemd/system`'dedir ve paketinkini gizler: önce
`sudo sh ser2netweb-install.sh --uninstall` (veri kalır), sonra paket.

### Paket depoları (apt, dnf, zypper)
Aynı paketler GitHub Pages'teki imzalı depolardan da gelir,
<https://haliskilic.github.io/ser2netweb/packages/>; böylece paket yöneticisi onları güncel tutar (en
yeni üç sürüm, x86_64 ve arm64; güncelleme, kaldırma ve nasıl denetlendikleri
[docs/PACKAGES.md](../PACKAGES.md)'de):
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
[`packaging/linux/ser2netweb-archive-keyring.asc`](../../packaging/linux/ser2netweb-archive-keyring.asc)):
dnf ilk kurulumda onu gösterir, yalnızca bu parmak iziyle onaylayın. Depodaki `.rpm`
dosyaları da bu anahtarla imzalıdır; dnf ve zypper ikisini de denetler: her paketin
SHA-256'sını taşıyan depo meta verisini ve her paketin kendi imzasını (`repo_gpgcheck=1`;
dnf için `gpgcheck=1`, zypper için `pkg_gpgcheck=1`: zypper bu olmadan, meta verinin imzası
geçerliyse paketin imzasına bakmaz). Paketler imzalanmaya başlamadan önce indirilmiş bir
`ser2netweb.repo` `gpgcheck=0` der ve çalışmaya devam eder (meta veri yine denetlenir);
dosyayı yeniden indirmek (zypper'da depoyu kaldırıp yeniden eklemek) paket denetimini de
açar.
GitHub'daki sürümün `.rpm` dosyaları aynı paketlerin imzasız derlemesidir (`SHA256SUMS`,
`gh attestation verify`); ayrıntılar [docs/PACKAGES.md](../PACKAGES.md)'de.

### pipx / pip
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
gerekmez) ve `all` ekleri isteğe bağlı paketleri ekler (sonradan:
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

### Homebrew (macOS, Linux)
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

### Arch Linux (AUR)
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

### Snap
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

### Komut satırı seçenekleri
`python3 ser2netweb.py [seçenekler]`, `ser2netweb-linux-x64 [seçenekler]`,
`ser2netweb-windows-x64.exe [seçenekler]` (`--help` hepsini, `history verify`, `history export`
ve `backup decrypt` komutlarıyla birlikte listeler; her komutun kendi `--help`'i vardır).
Başlatma script'inin
2.9.x'e kadarki adı `ser2net.py` da çalışmaya devam eder ve aynısını yapar; onu kullanan
unit'ler ve script'ler değişiklik gerektirmez:

| Seçenek | Ne yapar |
|---|---|
| `--data-dir KLASÖR` | `config.json`, yedekleri, log'lar ve trace'lerin yeri (varsayılan: `ser2netweb.py`'nin ya da binary'nin yanındaki `data/`, Scoop'unki için onun persist klasöründe; `.deb` / `.rpm` / AUR paketininki için `/var/lib/ser2netweb`; `packaging/` içindeki tariflerle derlenmiş bir dağıtım paketi için o paketin servisinin veri dizini (`/var/lib/ser2netweb`; FreeBSD'de `/var/db/ser2netweb`, MacPorts'ta `/opt/local/var/db/ser2netweb`; daha eski bir paketin bıraktığı gibi yalnızca kullanıcının veri klasöründe bir `config.json` varken o klasör; `--about` o zaman `Build: distribution package (<dağıtımın adı>)` der, bkz. [docs/maintainers/PACKAGING.md](../maintainers/PACKAGING.md)); pip / pipx, winget ya da Chocolatey kurulumu için kullanıcının veri klasörü, bkz. *pipx / pip* ve *Windows paket yöneticileri*; Homebrew'unki için `$(brew --prefix)/var/ser2netweb` ya da 3.0.0'ın orada kullandığı kullanıcı veri klasörü, bkz. *Homebrew*; snap'inki için, root olarak, `/var/snap/ser2netweb/common/data`); ser2netweb'e kendine ait bir klasör verin |
| `--config DOSYA` | başka bir yerdeki `config.json`; veri klasörü o zaman onun klasörüdür |
| `--reconfigure` | yönetim arayüzünün adresini ve portunu konsolda yeniden sorar, sonra başlar |
| `--online` | bağımlılık kurulumu `vendor/wheels/`'te olmayan bir wheel için PyPI'ye başvurabilir (kaynak kurulum) |
| `--no-bootstrap` | bağımlılık kurulumunu atlar (paketler zaten yüklü) |
| `--version` | sürümü yazıp çıkar |
| `--about` | Python, OpenSSL ve bileşenlerin sürümlerini ve her birinin nereden yüklendiğini yazar |
| `--licenses` | ser2netweb'in ve içindeki her bileşenin lisans metinlerini yazar |
| `--healthcheck` | bu veri klasörünün çalışan kopyası `/healthz`'e yanıt veriyorsa 0, vermiyorsa 1 ile çıkar |
| `--set-password KULLANICI` | yerel bir hesabın parolasını belirler (hesap yoksa admin olarak açar), oturumlarını kapatır ve iki adımlı girişini kapatır; ser2netweb çalışırken de |
| `--sign-out-all` | web arayüzündeki bütün oturumları kapatır (yeni oturum anahtarı) |
| `--reload` | bu veri klasörüyle çalışan ser2netweb'in `config.json`'u yeniden uygulamasını sağlar (SIGHUP ve `systemctl reload` da aynısını yapar) |
| `--check-update` | `config.json`'daki kaynaklarla (varsayılan GitHub) daha yeni bir sürüm olup olmadığına hemen bakar ve bu kurulumun nasıl güncelleneceğini söyler; çıkış 0 güncel, 2 daha yeni bir sürüm var, 1 kontrol başarısız ya da reddedildi (bkz. *Güncellemeler*) |
| `--make-update-mirror KLASÖR`, `--version X` | en son sürümü (ya da X'i) GitHub'dan `SHA256SUMS` ve GitHub onaylarıyla kontrol ederek KLASÖR'e doldurur; güncelleme kaynağı o klasör olan düğümler için (bkz. *Güncellemeler*); `--version` tek başına sürümü yazar |
| `--update`, `--version X`, `--from KLASÖR`, `--yes` | daha yeni bir sürüm olup olmadığına bakar, bu kuruluma ait dosyayı indirip doğrular ve kurar; bu tür kurulum bir güncellemeyi kendi kendine kurabiliyorsa (Windows exe'si ve servisi, Linux binary'si, bir pip ortamı; değilse bunu söyler); `--yes` verilmedikçe önce sorar; `--version X`: yalnızca o sürüm; `--from KLASÖR`: `config.json`'daki kaynaklar yerine bir klasörden; çıkış 0 kuruldu ya da güncel, 1 kurulmadı (bkz. *Güncellemeler*) |
| `--install-service`, `--uninstall-service`, `--service-name AD`, `--allow-unsafe-location` | Windows servisi ([`docs/WINDOWS.md`](../WINDOWS.md)) |

`--set-password`, `--sign-out-all`, `--reload`, `--about`, `--licenses`, `--version`,
`--healthcheck`, `--check-update`, `--make-update-mirror` ve `--update` işini yapıp çıkar;
diğerleri ser2netweb'i başlatır.

### Ortam değişkenleri
Bir konteynerin, servis unit'inin ya da bir script'in bir çalıştırma için verdiği ayarlar
(her biri kendi özelliğiyle birlikte anlatılıyor):

| Değişken | Ne ayarlar |
|---|---|
| `SER2NETWEB_BIND_IP`, `SER2NETWEB_PORT` | yönetim arayüzünün adresi ve portu; her açılışta `config.json`'un önüne geçer (`*`: IPv4 ve IPv6 bütün arayüzler); her biri tek başına da çalışır: yalnızca port verilirse bağlanılan IP `config.json`'daki kalır (3.0.0, bağlanılacak IP verilmeden ayarlanan portu yok sayıyordu) |
| `SER2NETWEB_ADMIN_PASSWORD_FILE`, `SER2NETWEB_ADMIN_USER` | hiç hesap yokken ilk admin hesabı, bir dosyadan (Docker secret) |
| `SER2NETWEB_NODE_NAME` | bu kopyanın adı |
| `SER2NETWEB_PUBLIC_URL`, `SER2NETWEB_TRUSTED_PROXIES` | Ayarlar → Reverse proxy'nin ayarladıkları |
| `SER2NETWEB_LOG_STDOUT=off` | log satırları yalnızca `all.log`'da |
| `SER2NETWEB_LOW_PORTS=1` | Docker: host ağında 1024 altı portlar |
| `SER2NETWEB_LOOP_WATCHDOG` | event loop watchdog'unun saniye cinsinden sınırı (`0`: kapalı) |
| `SER2NETWEB_WINDOWS_LOOP=proactor`, `SER2NETWEB_WINDOWS_SERIAL=pyserial` | Windows: olay döngüsü, seri port sınıfı |
| `SER2NETWEB_LIB_OVERRIDE` | Python modülleri gömülü olanlardan önce yüklenen bir klasör (ldap3, LGPL) |
| `SER2NETWEB_SOURCE_URL` | değiştirilmiş bir kopya için alt bilgideki kaynak kod bağlantısı |
| `SER2NETWEB_ARCHIVE_FOLDERS` | bir klasör arşiv hedefinin kullanabileceği klasörler (`:` ile ayrılır, Windows'ta `;`; bkz. *Arşiv hedefleri*) |

2.9.x'e kadar adları `SER2NET_` ile başlıyordu (`SER2NET_BIND_IP` vb.). Eski adlar
çalışmaya devam ediyor; onları kullanan compose dosyaları, unit'ler ve script'ler değişiklik
gerektirmez. Bir değişkenin iki adı birden ayarlıysa `SER2NETWEB_` ile başlayan geçerlidir,
boş bir değer verilmiş olsa bile.

### Offline kurulum (internetsiz makine)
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
wheel'lerini de indirip kurun: `pip download -r requirements/optional.txt -d vendor/wheels`
ardından `pip install --no-index --find-links vendor/wheels -r requirements/optional.txt`.
(Standalone binary bunları zaten içerir.)

### Kaynak kurulumu yükseltmek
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

### Docker
```bash
docker compose up -d        # önce docker-compose.yml'deki `devices:` ve `ports:` kısmını düzenleyin
```
Compose olmadan [`docs/DOCKER.md`](../DOCKER.md#plain-docker-run) içindeki `docker run`
komutunu kullanın (hazır imaj, `--restart unless-stopped`, `--init`, eşleme portları,
`/dev/serial/by-id` cihaz yolu, log sınırı).
Hazır imaj (her sürümde; amd64, arm64 ve 32-bit Raspberry Pi OS gibi 32-bit ARM için
arm/v7): `docker pull ghcr.io/haliskilic/ser2netweb:latest`
(ya da `:3.2`, `:3.2.0`); `docker-compose.yml` bunu kullanır. 2.9.x'e kadar imaj
`ghcr.io/haliskilic/ser2net` idi: o imaj artık yok (2026-11-13'ten beri `docker pull`
başarısız olur, 2.x imajları da GHCR'da değildir); imajı `ghcr.io/haliskilic/ser2netweb`
olarak değiştirin.
2.9.x'ten kalan bir container'ı ya da compose dosyasını taşımak:
[`docs/DOCKER.md`](../DOCKER.md#upgrading-from-29x). Aynı imaj, aynı digest ve etiketlerle,
Docker Hub'da da `docker.io/haliskilic/ser2netweb` olarak vardır (`docker pull
haliskilic/ser2netweb:latest`). Sürümler arasında Debian/Python
tabanı değişince `:latest` ve `:X.Y` yeni tabanla yeniden derlenir (haftalık kontrol;
`:X.Y.Z` yayımlandığı gibi kalır) — bkz. [`docs/DOCKER.md`](../DOCKER.md).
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
[`docs/DOCKER.md`](../DOCKER.md#ports-and-networking)).
İmajda `HEALTHCHECK` var (`ser2netweb --healthcheck`). Reverse proxy arkasında
`SER2NETWEB_PUBLIC_URL` ve `SER2NETWEB_TRUSTED_PROXIES`, Ayarlar → Reverse proxy'nin yaptığını
yapar ([`docs/REVERSE-PROXY.md`](../REVERSE-PROXY.md)). Ayrıntılar:
[`docs/DOCKER.md`](../DOCKER.md).

### Klasik ser2net'ten geçiş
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
  altında *1024 altı portlar*);
- TLS / istemci sertifikası satırlarını ve devre dışı gelenleri kontrol edin.

Bir eşleme seri cihazını açık tutar: açılış dizgesi (openstr) her istemci için değil, port
açıldığında bir kez gönderilir ve oturumlar arasında başka programlar cihazı kullanamaz;
klasik ser2net'in yaptığı gibi olsun isterseniz bir TCP sunucu eşlemesinde **Seri portu
yalnızca bir istemci bağlıyken aç**'ı işaretleyin. Bir UDP bağlantısının sabit uzak
adresleri (4.x `remaddr: !adres,port` ve `connback`, 3.x portlu `remaddr`) UDP hedefleri,
dosyanın ayarladığı `chardelay` (`chardelay: true`, `chardelay-scale` / `-min` / `-max`,
`sendon`; raw bağlantıda) paketleme, bir rotator da TCP bağlantıları üye olan, sırayla
dağıtan bir port havuzu olur; her biri önizlemede bir notla gösterilir.
Adımlar, farklar ve seçenek tablosu (İngilizce):
[`docs/MIGRATING-FROM-SER2NET.md`](../MIGRATING-FROM-SER2NET.md).

---

## Kullanım

- **Eşleme ekle:** Ad, tür (Seri ↔ Ağ / Seri ↔ Seri), seri port + parametreler,
  ağ modu (server/client/udp), protokol, bind/remote IP:port, erişim kuralları.
- **Başlat/Durdur/Yeniden başlat/Kopyala/Sil:** her satırda. Bağlı istemci varken
  Durdur ve Yeniden başlat önce sorar (istemcilerin bağlantısı kesilir; durdurulan eşleme
  durdurulmuş kalır); Sil, silme varsayılan olarak kaydedilince eşlemenin log ve trace
  dosyalarını da siler (bir eşlemenin her değişikliği o zamana kadar canlıdır:
  [Canlı ve varsayılan ayarlar](#canlı-ve-varsayılan-ayarlar)). **Kopyala**,
  `<ad> (copy)` (`(copy 2)`, …) adlı kapalı bir kopya oluşturur: bir sonraki boş port
  (taşıma protokolü ve adresine göre, ser2netweb'in kendi portlarından biri değil; 65535'ten
  sonra aşağı doğru aranır), MQTT client ID'si yok, base topic `<topic>-copy` (`-copy-2`,
  …) ve yeni adından türeyen bir Sparkplug B edge düğüm ID'si; böylece seri portu
  değiştirilince orijinalin yanında çalışabilir. Eşlemesi başlamayan bir kaydetme, Başlat
  ya da Yeniden başlat nedenini tek bir bildirimde söyler (portunu başka bir program
  dinliyorsa ne yapılacağıyla, bir dinleyici yeniden denenirken de orada dinleyebilir
  olunca başlatılacağıyla).
- **Düzenle:** eşleme değişmeden önce açılmış bir düzenleme formu (başka bir kullanıcı ya da
  sekme, bir başlatma ya da durdurma, REST API) kaydedilmez: girdiğin değerler ve bir notla
  geri gelir; yeniden kaydetmek o değişikliklerin yerine bunları yazar. Eşlemesi bu arada
  silinmiş bir form yeni bir eşleme olarak geri gelir. **Uygula** eşlemeyi canlı değiştirir;
  **Uygula ve varsayılan olarak kaydet** onu bir sonraki başlatmanın çalıştıracağı varsayılan
  da yapar; eşlemenin canlı değişikliği varsa form varsayılandan farklarını ve
  **Varsayılana dön**'ü gösterir.
- **Satırın düğmeleri** (3.8.0): her rol için **Konsol** ve **Geçmiş**; operator ve
  admin'ler için **Başlat** / **Durdur** / **Yeniden başlat**, **Düzenle**, **Kopyala** ve
  **Sil**. Eşlemenin günlüğü ve trace dosyaları **Geçmiş**'in sekmeleridir (3.8.0 öncesinde
  satırdaki **Log** ve **Trace** düğmeleriydi; **Konsol** da **İzle**'ydi). Önyükleyicisi
  olan bir eşleme, operator ve admin'lere türünü, durumunu ve bir **Önyükleyici** düğmesini
  de gösterir: bkz. [Önyükleyici ortamı](#önyükleyici-ortamı).
- **Konsol:** tarayıcıda canlı seri terminal (xterm.js); salt okunur olmayan ağ
  eşlemelerinde operator'ler cihaza yazabilir (Modbus gateway konsolu yalnızca hattı izler
  ve hex görünümünde açılır); konsoldaki **BREAK gönder** düğmesi, telnet istemcisinin
  BREAK'i gibi seri hattı 0,25 sn break durumunda tutar (denetim kaydına `mapping_break`
  olarak yazılır). Hex görünümü iki yönü gösterir; viewer'lar yalnızca cihazın
  gönderdiklerini görür. Eşleme durunca ya da yeniden başlayınca konsol bunu söyler ve
  kendiliğinden yeniden bağlanır; yetişemeyen bir tarayıcıya kaç bayt kaçırdığı söylenir.
  Türkçe (ya da başka) harfleri tek baytlı bir kod sayfasıyla gönderen bir cihaz için
  eşlemenin *Konsol metin kodlaması* ayarını seç (varsayılan UTF-8; ISO-8859-9,
  Windows-1254, CP857, ISO-8859-1, Windows-1252, CP437): konsol cihazın metnini bununla
  gösterir, yazılanı bununla gönderir; hex görünümünün metin sütunu da. Köprü baytları her
  durumda değiştirmeden iletir. Operator konsolunun yanındaki **Komutlar** paneli kayıtlı
  komutları ve dizileri tutar, onları sunucuda çalıştırır (birden çok eşlemede birden de)
  ve XMODEM / YMODEM ile dosya gönderir: bkz.
  [Konsol komutları ve diziler](#konsol-komutları-ve-diziler).
- **Geçmiş:** üç sekmeli bir panel. **Trafik geçmişi**: eşlemenin oturumları ve olayları,
  oldukları anda kaydedilir ([Geçmiş sekmesi](#geçmiş-sekmesi)). **Günlük**: eşlemenin
  günlüğü, ser2netweb'in onunla yaptıkları — başlatma ve durdurmalar, bağlanan ve ayrılan
  istemciler, hatalar ve uyarılar (en yeni üstte, sekme gösterilirken 5 saniyede bir
  yenilenir, yeniden başlatmadan sonra da kalır; `logs/<id>.log`). **Dosyaya kayıt**
  (operator'ler: trace'ler cihaza gönderileni de içerir): aşağıya bakın. Günlük ve Dosyaya
  kayıt sekmeleri ilk gösterildiklerinde yüklenir; sekmeler arasında ok tuşlarıyla geçilir.
- **Geçmiş → Dosyaya kayıt** (operator): eşlemenin trace dosyaları; listelenir, indirilir ve
  silinir (tek dosya ya da tümü, denetim kaydına yazılır). **Süreli kayıt:** trace'i kapalı
  bir eşlemede *Kaydet*, trafiği 15 dakika, 1 saat ya da 24 saat boyunca kaydeder ve sonra trace'i
  kendiliğinden kapatır — diski dolduran bir trace'i açık bırakmadan bir arızayı yakalamak
  için. İstemciler bağlı kalır (eşleme yeniden başlatılmaz), trafik
  `traces/<id>-capture.log` dosyasına yazılır, *Şimdi durdur* kaydı erken bitirir ve bitiş
  zamanı saklanır (`config.json` içinde `options.trace_until`): yeniden başlatma kaydı ne
  kaybettirir ne de uzatır. *Trace dosya adı* ayarlı bir eşleme sürekli kaydedilir ve bu
  özellik onu asla kapatmaz. Başlatma, durdurma ve kendiliğinden bitiş denetim kaydına
  yazılır.
- **Ayarlar:** *Parolanı değiştir*, **iki adımlı giriş**, **web arayüzü erişimi** (giriş zorunlu /
  parolasız rol), admin TLS (yol ver, dosyaları yükle veya self-signed üret; daha önce üretilen çift `*.bak`
  olarak saklanır; yeni bağlantılar hemen kullanır, yeniden başlatma gerekmez), **REST API
  token'ları** üret/iptal et ya da ilk token'ın yalnızca rolünü değiştir (tek seferlik
  token'ın Kopyala düğmesi var), **Eşlemeleri dışa / içe aktar** (JSON; içe aktarma
  canlıdır), **Yapılandırma yedekleri** (kayıtlı bir `config.json`'u geri yükle;
  *config.json'u yeniden yükle*: ikisi de varsayılanları koyar, canlı değişiklik korunur),
  **Saklama süresi** ve **bu kurulumun
  adı** (Yönetim arayüzü; ya da `SER2NETWEB_NODE_NAME`): bildirimler, tarayıcı sekmesi, üst bar
  ve LAN cluster'ın filo görünümü, aynı makinedeki kurulumların paylaştığı host adı yerine
  bunu kullanır; genel JSON webhook'u ayrıca `hostname` ve `instance_id` alır. Yönetim
  arayüzü panelinde arayüzün sunduğu adres ve protokol, `config.json`'da değişip bir sonraki
  açılışı bekleyen adres ve bu kurulumda adresin nasıl değiştiği görünür (Docker:
  `SER2NETWEB_BIND_IP` / `SER2NETWEB_PORT`; Windows servisi: `--reconfigure` ile yeniden kurulum;
  diğerleri: `--reconfigure` ile başlatma). Kaydedilen bir form sayfaya, kendi bölümüne döner
  ve sonucu orada yazar (`/settings#<bölüm>`'e `303`); sayfayı yenilemek ya da Geri formu
  yeniden göndermez (yeni bir token üretmez, yedeği yeniden yüklemez). Reddedilen bir form
  (`400`), nedeniyle birlikte yazılanları korur (parola ve anahtarlar yeniden yazılır).
  Arayüzü HTTP ile HTTPS arasında değiştiren bir TLS değişikliği, devam edilecek adresi
  söyleyen sayfanın kendisiyle yanıt verir. İki adımlı giriş sayfası da aynı şekilde
  çalışır.
- **/metrics:** Prometheus formatında metrikler (web arayüzü oturumuyla; REST API
  token'ıyla: `/api/v1/metrics`, bkz. REST API): eşleme başına etkin olup olmadığı
  (`ser2net_mapping_enabled`: bilerek durdurulan eşleme 0'dır, hata veren eşlemeyle
  karışmaz), çalışıp çalışmadığı, durumu (`ser2net_mapping_state`, her durum için bir seri,
  geçerli olan 1), istemcileri, gelen / giden / atılan baytlar, yeniden bağlanmalar
  (bunlardan seri portun açılamadığı denemeler, `ser2net_mapping_open_failures_total`, ve
  açık portun kaybedilmesi, `ser2net_mapping_device_lost_total`) ve düşürülen yavaş
  istemciler (dışa bağlanan eşlemede bağlantının açık olup olmadığı,
  `ser2net_mapping_link_up`, ve başarısız bağlanma denemeleri,
  `ser2net_mapping_connect_failures_total`); süreç için sürüm (`ser2net_build_info`),
  başlangıç zamanı (`ser2net_start_time_seconds`), açık dosya sayısı ve sınırı
  (`ser2net_open_fds`, `ser2net_fd_limit`, POSIX), yönetim arayüzünün bağlantıları, süren ve
  sıra bekleyen TLS el sıkışmaları, kabulden hemen sonra reddedilen bağlantılar
  (`ser2net_connections_refused_total`, nedene göre), veri klasörünün diski
  (`ser2net_data_free_bytes`, `ser2net_data_size_bytes`) ve orada trace'lerle log'ların
  kapladığı yer (`ser2net_traces_bytes`, `ser2net_logs_bytes`); kullanılan TLS
  sertifikalarının bitiş zamanı (`ser2net_tls_certificate_expiry_seconds`, Unix zamanı:
  yönetim arayüzününki ve etkin her TLS eşlemesininki; kalan gün sayısıyla birlikte
  `/api/v1/status` içinde `certificates`); bir Modbus gateway'in
  periyodik okuduğu her unit için yanıt verip vermediği (`ser2net_modbus_unit_up`) ve
  başarısız okumaları (`ser2net_modbus_unit_poll_errors_total`); MQTT'ye yayın yapan bir
  eşlemenin broker'ına bağlı olup olmadığı (`ser2net_mqtt_connected`) ve broker'a teslim
  edemediği mesajlar (`ser2net_mqtt_messages_dropped_total`); ayrıca `ser2net_up`, açılıştan beri görülen sistem saati atlamaları
  (`ser2net_clock_steps_total`), eşleme
  sayısı (`ser2net_mappings_total`), bir eşlemenin veri yok alarmında olup olmadığı
  (`ser2net_mapping_no_data`) ve event loop'un geciken kalp atışları
  (`ser2net_event_loop_stalls_total`, gecikmesi `ser2net_event_loop_lag_seconds`). Her
  serinin `# HELP` ve `# TYPE` satırı vardır. Oturum olmadan gelen bir scraper `401` alır (tarayıcı giriş
  sayfasına yönlenir) ve başarılı scrape'ler `all.log`'a yazılmaz.

### Başka programlarla paylaşılan seri portlar (Linux)

Programların hepsi kilit kullanmadıkça hiçbir şey diğer programları bir seri porttan uzak
tutmaz; çekirdek konsolu, oturum açma istemi (login prompt) ve ModemManager da bir portu
sormadan kullanır. ser2netweb bu durumda portun baytlarını onlarla paylaşır (araya karışan
karakterler, Modbus timeout'ları), oturum açma istemi de her yeniden başladığında portu
kapatır (hang-up). Panodaki *Algılanan seri portlar* listesi böyle portları işaretler
(**çekirdek konsolu**, **oturum açma istemi**, **ModemManager**, ser2netweb'in açamayacağı bir
port için de **erişim yok**);
böyle bir portu açık tutan eşleme de bunu durumunun altında söyler (kapatılıp hemen yeniden
açılan port da orada sayılır).
- **Çekirdek konsolu, oturum açma istemi** (Raspberry Pi'nin GPIO UART'ı, bir VM'nin seri
  konsolu): Raspberry Pi'de `sudo raspi-config` → Interface Options → Serial Port çalıştır,
  login shell sorusuna *No*, seri donanım sorusuna *Yes* de. Diğer sistemlerde çekirdek
  komut satırından `console=ttyS0` değerini kaldır ve oturum açma istemini kapat:
  `sudo systemctl mask --now serial-getty@ttyS0.service`.
- **ModemManager** (masaüstü Ubuntu / Fedora; Arduino gibi USB CDC `ttyACM*` cihazlar):
  cihazı rahat bırakmasını bir udev kuralıyla söyle, örneğin
  `/etc/udev/rules.d/99-ser2netweb.rules` dosyasına
  `ATTRS{idVendor}=="2341", ENV{ID_MM_DEVICE_IGNORE}="1"` yazıp
  `sudo udevadm control --reload && sudo udevadm trigger` çalıştır.
- **Permission denied:** pano cihazın ait olduğu grubu ve neyin eksik olduğunu söyler (bkz.
  Gereklilikler); **meşgul port:** portu bu ser2netweb'in hangi eşlemesinin açık tuttuğunu ya da
  başka bir programın ne tür bir kilit tuttuğunu söyler.

**Linux seri port sorun giderme** ([`docs/LINUX-SERIAL.md`](../LINUX-SERIAL.md), İngilizce):
panoda görünen mesajlardan nedene giden bir tablo (`[Errno 13] Permission denied`: grup;
`[Errno 16] Device or resource busy` ya da TIOCEXCL: ModemManager, klasik ser2net ya da
brltty portu tutuyor; `Could not exclusively lock port`: başka bir ser2netweb ya da picocom /
tio; `device missing` / `[Errno 2]`: cihaz yok ya da adı değişti), seri grubunun
bulunması (`stat -L -c %G /dev/ttyUSB0`, systemd'de `SupplementaryGroups=`, Docker'da
sayısal GID), udev kuralları, kararlı cihaz adları (`/dev/serial/by-id`, `by-path`, USB
kimliği), portu kimin tuttuğu (`fuser`, `lsof`, `LCK..` dosyaları), ModemManager, brltty
(Ubuntu'da CH340 adaptörlerini kapar) ve Raspberry Pi UART'ları (`/dev/serial0`; Pi 3/4'ün
mini UART'ı parity desteklemez, Modbus RTU 8E1 için `dtoverlay=disable-bt` ile PL011
gerekir).

## Canlı ve varsayılan ayarlar

Bir eşlemenin ya da CAN hattının değişikliği hemen uygulanır ve **canlıdır**: eşleme formu,
CAN hattı formu, çalışan bir hattın ayar paneli, başlatma, durdurma, yeniden başlatma,
Kopyala, Sil, bir içe aktarma, bir küme düğümünün uzaktan düzenlemesi ve REST API'nin POST /
PUT / PATCH / DELETE çağrıları. `config.json` her eşlemenin ve hattın **varsayılanını**
tutar: ser2netweb'in yeniden başlayınca çalıştırdığı. Bir değişiklik **varsayılan olarak
kaydedilene** kadar yeniden başlatma (bir güncellemeninki de) varsayılana döner. Diğer bütün
ayarlar (hesaplar, token'lar, Ayarlar bölümleri, port havuzları, …) eskisi gibi hemen
kaydedilir; `config.json`'un biçimi değişmez.

- **Nerede görünür:** canlı değişikliği olan bir satırda **Canlı değişiklik** etiketi vardır
  (**Canlı eklendi**: yalnızca canlı olarak var); canlı silinen bir eşleme ya da hat,
  `config.json`'da hâlâ olduğu için listesinde gri bir **Canlı silindi** satırı olarak
  kalır. Listenin üstündeki bir uyarı bunları sayar ("Eşlemelerin 3 canlı değişikliği
  varsayılan olarak kaydedilmedi: ser2netweb yeniden başlayınca kaybolur") ve **Tümünü
  varsayılan olarak kaydet** ile **Varsayılana dön** düğmelerini sunar; panonun uyarısı CAN
  hatlarının canlı değişikliklerini de gösterir. Eşleme formu, bir CAN hattının formu ve
  sayfası **Varsayılandan farklar**ı gösterir (ayar, varsayılanı, canlı değeri; bir parola
  yalnızca değişti diye).
- **Kaydetme ve geri dönme:** her satırda **Varsayılan olarak kaydet** ve **Varsayılana dön**
  (ikisi de önce sorar), formlarda **Uygula** (canlı) ya da **Uygula ve varsayılan olarak
  kaydet** (ikisi birden; kaydetme reddedilirse değişiklik canlı kalır ve bildirim nedenini
  söyler). *Varsayılana dön* varsayılanı geri getirir ve çalışan hemen ona uyar: canlı
  eklenen bir eşleme silinir, canlı silinen geri gelir, adaptör ayarları canlı değiştirilmiş
  bir CAN hattı varsayılan ayarlarla yeniden başlar. Bir eşlemeyi değiştirebilen (operator)
  onu kaydedebilir ya da geri döndürebilir; bir CAN hattınınki, düzenlemeleri gibi admin
  ister (ayar paneli izin verildiğinde operator'lere açık kalır).
- **Çakışmalar:** kaydedilen ya da geri döndürülen, bir düzenlemenin uyduğu kurallara uyar
  (ser2netweb'in kendi portları, port havuzları, etkin başka bir eşlemenin kullandığı seri
  port, yönetim arayüzünün TLS anahtarı, MQTT client ID'leri ve topic'leri); tek başına
  kaydedilen, diğerlerinin varsayılanlarına da uymalıdır. A eşlemesi
  canlı olarak B eşlemesinin varsayılanının hâlâ kullandığı porta geçtiyse A'yı tek başına
  kaydetmek B'nin adıyla reddedilir: B'yi de varsayılan olarak kaydedin ya da hepsini.
  Varsayılana dönmek de diğerlerinin canlı hâllerine göre aynı şekilde denetlenir.
- **Dosyalar:** canlı bir silme, eşlemenin log ve trace dosyalarını (bir CAN hattının
  veritabanları ve oynatmalarıyla klasörünü) silme varsayılan olarak kaydedilene kadar
  korur; böylece *Varsayılana dön* onları bulur. Yalnızca canlı olarak var olan bir eşleme
  ya da hat, silinince ya da varsayılana döndürülünce dosyalarıyla gider. Bir CAN hattının
  canlı olarak ayrılan veritabanı dosyası, hattın varsayılanı onu bağladıkça kalır (REST
  yanıtında `"kept": true`) ve hiçbiri bağlamayınca gider. Süreli bir kaydın bitişi varsayılanda da
  tutulur (yeniden başlatmadan eskisi gibi sağ çıkar).
- **Yeniden başlatma, yeniden yükleme, geri yükleme, güncelleme:** yeniden başlatma
  varsayılanları çalıştırır; düşürdüğü canlı değişiklikler log'da ve denetim kaydında
  (`live_changes_dropped`) adlarıyla yazılır. `config.json`'u yeniden yüklemek (SIGHUP,
  `--reload`, *config.json'u yeniden yükle*) ve bir yedeği geri yüklemek yeni varsayılanlar
  koyar: canlı değişikliği olmayan bir eşleme ya da hat yeni varsayılanını çalıştırır,
  olan canlı değişikliğini korur (ve onu yeni varsayılana göre gösterir); varsayılanları
  korunan bir canlı değişiklikle çakışacak bir yeniden yükleme onun adıyla reddedilir. Bir
  güncellemenin *Kur*'u düşüreceği canlı değişiklikleri listeler ("N canlı değişiklik
  varsayılan olarak kaydedilmedi ve kaybolacak") ve *Yine de kur* ile devam eder;
  *Otomatik* mod yine de kurar ve log satırı kaç tanesini düşürdüğünü söyler.
- **İçe aktarma:** bir içe aktarma (Ayarlar, `POST /api/v1/import`, bir yedeğin yalnızca
  eşlemeleri) de canlıdır: yeniden başlatmadan sonra da kalması için varsayılan olarak
  kaydedin. Getirdiği port havuzları kaydedilir, eşlemelerinin önyükleyici ayarları da
  (3.9.0: bir yöneticinin içe aktarması).
- **REST API ve küme:** `GET /api/v1/live-changes`, `.../save-default`, `.../revert`
  ([REST API](#rest-api)); filo görünümü bir eşin canlı değişikliklerini aynı düğmelerle
  gösterir (3.4.0 ya da sonrasını çalıştıran bir eş: [LAN cluster](#rest-api-ve-lan-cluster)).
- **Denetim kaydı:** canlı bir düzenleme kaydını korur (`mapping_save`, `api_mapping_patch`,
  `can_bus_update`, …), ayrıntısının sonunda `(live)` ile; kaydetme ve geri dönme
  `mapping_save_default`, `mapping_revert`, `can_bus_save_default`, `can_bus_revert`,
  `live_save_all`, `live_revert_all` (REST API'ninkiler başında `api_` ile).

## Seri ve ağ hatlarının trafik geçmişi

Her eşleme bir trafik geçmişi tutar (varsayılan olarak açık, hat başına 100 MB,
`data/history/`): hatta kimin konuştuğu, ne zaman, cihaza ne gidip ne geldiği. Bu bölüm bir
seri ya da ağ hattının neleri kaydettiğini ve bir kısmının sanal cihaz olarak nasıl geri
oynatıldığını anlatır; Geçmiş sekmesi, indirmeler, boyut ayarları ve yetkiler geçmişin kendi
bölümünde anlatılır.

### Neler kaydedilir

**Oturumlar.** Bir hatta konuşan her taraf kendi numarası olan bir oturumdur (numaralar
yeniden başlatmalardan sonra da sürer); 0 numaralı oturum cihaz tarafının kendisidir. Bir
oturum türünü, adresini (`ip:port`), kullanıcıyı, rolünü ve yazıp yazamayacağını; kapanınca
da nedenini ve iki yönde kaç bayt geçtiğini kaydeder (*in*: cihaza doğru gönderdiği, *out*:
ona gönderilen). Hattın henüz geçmişi yokken bağlanmış bir taraf (geçmiş sonradan açıldı,
kapatılıp yeniden açıldı, yavaş bir başlangıç) oturumunu ilk kaydedilen baytlarıyla (yalnızca
izleyen biri ona gösterilen ilk şeyle) alır, `resumed` olarak işaretli: gönderdikleri hiçbir
zaman 0 numaralı oturum olarak kaydedilmez. Sürdürülen bir oturumun kapanışında `resumed_at`
vardır: bayt sayıları bağlantının tamamınındır. Açılan bir geçmiş `history-on` olayıyla
başlar.

| Tür | Kim | Kullanıcı |
|---|---|---|
| `raw`, `telnet`, `rfc2217` | eşlemenin portuna bağlanan bir TCP istemcisi | — (`tls_subject`: TLS istemci sertifikası) |
| `tls` | aynısı TLS üzerinden (`protocol` hangisi olduğunu söyler) | — (`tls_subject`) |
| `connect-out` | dışarı bağlanan bir eşlemenin hedefine bağlantısı | — |
| `udp` | bir UDP eşlemesine gönderen her adres (2 dakika ya da eş zaman aşımı boyunca datagram gelmezse biter); saniyede en çok 20 yeni gönderen kendi oturumunu alır, ötekilerin datagramları bir oturumu paylaşır (`many senders`, sayıları tutulur) | — |
| `modbus-tcp` | bir Modbus geçidinin Modbus/TCP master'ı | — |
| `mqtt`, `sparkplug` | MQTT'den gelen yazmalar (`<base_topic>/tx`, bir noktanın `/set`'i) ya da Sparkplug B DCMD'leri | — (broker'ın istemcilerini broker bilir) |
| `console` | web konsolu (yazabilir: operatörler ve yöneticiler) | oturum açmış kullanıcı |
| `web` | bir hex görünümü ya da eşleme formundaki Modbus deneme okuması | oturum açmış kullanıcı |
| `job` | çalıştığı sürece bir konsol komutu, dizisi ya da dosya aktarımı veya bir önyükleyici ortamı işi (`job`: kimliği; gönderdikleri, BREAK'leri, aldıkları) | onu başlatan (bir hesap ya da bir token) |

**Trafik.** Seri porta ulaşan her şey, gönderen oturumun adına *cihaza* olarak kaydedilir;
ser2netweb'in kendisininkiler (yoklama metni, `openstr`, `closestr`, bir Modbus geçidinin
yoklaması, bir darbenin kapatma yazması, bir güvenli değer) 0 numaralı oturumdur. Cihazın
gönderdiği *cihazdan* olarak 0 numaralı oturuma kaydedilir (her istemci almıştır). Bir
Modbus geçidinin yanıtı tek bir isteyene gider: o oturumun adına, master'ın gönderdiği unit
id ve işlem numarasıyla kaydedilir, isteği de öyle; hiçbir isteğin beklemediği baytlar
*dropped* olarak işaretlenir. Seriden seriye köprü *A>B* ve *B>A* kaydeder. Kaydedilen trafik
gittiği gibi saklanır, cihaza yazılan parolalar dahil (gizleme yapılmaz). Her parça okunduğu
ya da yazıldığı zamanı taşır; yakalama noktaları trafiği geçmişe toplu halde verir (her 250
ms'de ya da 128 KB'ta bir), bu hiçbir zaman damgasını kaydırmaz. Toplanan trafik, kendisine
yapılan her şeyden önce, toplandığı geçmişe gider: bir temizleme hemen önce gönderileni de
siler, yeni bir boyut ya da geçmişin kapatılması o trafikten sonra gelir. Bir hattın geçmişi
kapalıyken o hattan bir şey toplanmaz; bir çökme en çok son topluluğu kaybettirir.

**Hat olayları**, her biri varsa ona neden olan kullanıcıyla ve adının yanında o kullanıcının
nasıl davrandığıyla (`auth`: `local`, `ldap`, `oidc`, `anonymous`, `token`, `cluster`;
`via`: bir küme çağrısının düğümü). Bir hesap adıyla, bir REST API anahtarı
`api-token:<ad>` olarak, bir küme düğümünün kullanıcısı `auth` `cluster` ile
`ali (via düğümA)` olarak gösterilir: yalnızca böyle adlandırılmış bir hesap kendi `auth`
değerini gösterir.

| Olay | Ne zaman |
|---|---|
| `port-open`, `port-close`, `port-error` | seri port açıldı (cihaz, ayarlar), kapandı, açılamadı ya da gitti (`lost`); başarısız bir açma her denemede değil, hata başına bir kez kaydedilir |
| `serial-setting` | bir RFC 2217 istemcisi bir ayarı ya da hattı değiştirdi (ayar, değer, önceki değer; port almadıysa `refused`), oturumunun adına, ya da bir iş DTR veya RTS'yi ayarladı (bir kartın sıfırlanması), işin adına; istemci ayrıldıktan sonra `serial-settings-restored` |
| `break` | bir seri BREAK (bir telnet istemcisinin, web konsolunun, bir işin) |
| `kick`, `refused` | yer açmak için atılan bir istemci (kendi oturumunun adına), izin listesi, en çok bağlantı sayısı ya da kapalı port yüzünden geri çevrilen bir bağlantı ya da datagram: adres ve neden başına dakikada en çok bir, hat başına dakikada en çok 20; kaç tanesinin atlandığı (`held`) ve kaç adresten geldiği bir sonrakiyle ya da dakika bitince (`why`: `held back`; en çok yeniden deneyen adreslerle `repeated` ve `repeats`) kaydedilir, böylece içeri alınmayan gönderenler geçmişi dolduramaz |
| `write-refused` | geri çevrilen bir yazma: MQTT'den ya da Sparkplug B'den (salt okunur, geçersiz, çok uzun, meşgul), salt okunur bir Modbus geçidinin geri çevirdiği bir istek, yalnızca dinleyebilen bir istemcinin girdisi; bir iş portu tutarken atılan baytlar ya da bir BREAK (`why` `held`, `job`: kimliği, `source`, `bytes`), oturum ve iş başına bir kez: toplamlar işin `hold-end`'inde |
| `live-change`, `start`, `stop`, `restart` | bir eşleme oluşturuldu, değiştirildi ya da silindi (canlı; içe aktarma, config.json'ın yeniden okunması, bir yedekten geri yükleme ve değişiklik geçmişinden geri yükleme ile de: `via`, `version`), başlatıldı, durduruldu, yeniden başlatıldı; hiçbir şey değişmeden kaydedilen bir form bir şey kaydetmez |
| `save-default`, `revert` | bir canlı değişiklik varsayılan olarak kaydedildi ya da geri alındı |
| `capture-start`, `capture-end` | süreli bir kayıt başladı, durduruldu ya da süresi doldu |
| `replay-start`, `replay-client`, `replay-end` | hattın bir oynatması (aşağıda) |
| `job-start`, `job-end` | bir konsol komutu, dizisi, dosya aktarımı ya da önyükleyici ortamı işi başladı ya da bitti, kendi oturumunda (`job`, `job_kind`, `title`; bitişte: `state`, `reason`, `detail`, `bytes_sent`, `discarded`) |
| `hold-start`, `hold-end` | bir iş portu yalnızca kendisi için aldı ya da bıraktı; bitiş, o arada diğer yazanların gönderip kaybettiklerini söyler (`discarded`: bayt; `sources`: kimden, bayt, BREAK, ayar değişikliği, mesaj sayısıyla) |
| `content-match`, `content-rule-off` | bir içerik uyarısının kuralı eşleşti (3.6.1'den beri), eşleştiği trafiğin zamanında: `rule` (adı, yoksa kısaltılmış deseni), `rule_index` (0'dan), `match` (`text`, `regex`, `hex`), `direction` (`from_device`, `to_device`; seriden seriye bir köprüde `from_device` A portunun gönderdiğidir); alıntı yok, çünkü izleyiciler hat olaylarını görür. Trafiğin 10 saniyesinde kural başına en fazla 10; bir kuralın fazlası 10 saniyesi bitince kaydedilir (`why`: `held back`, `held`), hat başına dakikada en fazla 60 (sonra dakika bitince `held` ile bir `held back`); kapatılan bir kural (`reason`) — bkz. [Trafik içeriği uyarıları](#trafik-içeriği-uyarıları) |

Bir yapılandırma değişikliğinin olayları config.json değişikliği aldıktan sonra yazılır:
başarısız bir silme ya da kaydetme bir şey kaydetmez. Bir silmeyi varsayılan olarak kaydetmek
de bir şey kaydetmez (eşlemenin hattı o zamana kapanmıştır; canlı silme kaydedilmişti).
Sistem saatindeki bir sıçramayı ve boşlukları (kaydedilemeyen trafik) geçmişin kendisi
kaydeder. Silinen bir eşleme geçmişini korur: bir yönetici silene kadar adıyla birlikte
silinmiş olarak listelenir. Bir cihazın modem hatlarındaki değişiklikler (CTS, DSR, CD, RI)
kaydedilmez.

Başka özellikler için `ser2netweb/history/capture.py` bir hatta kayıt yazan yardımcıları
içerir: `record_event(state, "m-<id>", what, user, **details)` (ayrıca `mapping_event`,
`bus_event`) ve `to_device()`, `received()`, `close(reason)` ile
`Session(line_of(state, key), kind, peer, user, role)`.

### Sanal cihaz olarak oynatma

Bir eşlemenin geçmişinden bir zaman aralığı ya da tek bir oturum, ser2netweb'in kaydedilen
cihaz gibi yanıt verdiği geçici bir TCP portunda geri oynatılabilir: bir istemci programını,
bir SCADA yapılandırmasını ya da bir betiği cihaz olmadan denemek için. **Seri porta hiçbir
şey gönderilmez.** Oynatmaları operatörler ve yöneticiler başlatıp durdurur; izleyiciler
listeyi portlar ve adresler olmadan görür (port, kaydedilen trafiği bağlanabilen herkese
verir); aynı anda en çok 8 tanesi çalışır, dizinleri ve bellekte tuttukları 64 MB'ı
paylaşır.

- **Zamanlı:** bağlanan her istemci cihaz tarafını kaydedildiği gibi, baştan alır: kaydedilen
  aralıklarla, daha hızlı ya da yavaş (*Hız*: 2 = iki kat hızlı) ya da olabildiğince hızlı
  (*Hız* 0); *Döngü* ile tekrar tekrar (bir tur en az 0,1 s sürer). Aralık oynatma
  başlarken sabitlenir. Oynatıldıkça geçmişten, bütün istemcileri ve turları için bir kez
  okunur (en çok 8 MB'ı tutulur; daha uzun bir aralığı her istemci kendisi okur) ve
  istemcinin aldığı kadar hızla gider; birbirine 10 ms'den yakın kayıtlar birlikte gider.
  İstemcinin gönderdiği yok sayılır; gönderme yönünü kapatan bir istemci (`nc -N`, `socat
  -u`) yayını yine alır ve aldığı sürece en çok bağlantı sayısından sayılır; göndermeyi
  bıraktıktan sonra boşta kalma süresi boyunca hiçbir şey almayan istemci bırakılır.
- **İstek/yanıt:** yoklamalı protokoller için. Bir oturumdan cihaza giden, cihazın yanıtına
  kadar bir istektir (parçaları arasında 50 ms'den az, en çok 4 KB), bir sonraki isteğe ya
  da bir saniyelik sessizliğe kadar geri gelen de yanıtı (en çok 64 KB); cihazın
  yanıtlamadığı bir istek dışarıda kalır, hiçbir zaman sonrakine eklenmez. Bir istemci
  kaydedilmiş bir istekle başlayan baytlar gönderdiğinde oradaki en uzun istek kaydedilen
  yanıtıyla yanıtlanır (istek birkaç kez yanıtlanmışsa her seferinde bir sonraki yanıt,
  kaydedildiği sırayla döner), ardından gönderdiğindeki bir sonraki istek: tek pakette gelen
  iki istek de yanıtlanır; hiçbir isteğin başlamadığı baytlar atlanır; daha uzun bir isteğin
  başlamadığı bir istek hemen yanıtlanır, daha uzun birinin başı olan gerisi için 0,2 s
  bekler; eşleşmeyen 1 MB gönderen istemcinin bağlantısı kesilir; yanıtlarını sorduğundan
  yavaş okuyan bir istemci onları okuduğu hızda alır. Eşleştirme, ne kaydedilmiş olursa
  olsun, istemcinin gönderdiği her bayt için aynı kısa süreyi alır. İstekler oynatma
  başlarken, bir düğümde bir oynatma için bir seferde dizinlenir (en çok 32 MB bellek, her
  farklı yanıt bir kez tutulur, 30 saniye ve kaydedilmiş 64 MB trafik; daha uzun bir aralık
  ilk kısmını dizinler ve bunu söyler; vazgeçilen bir başlatma dizinlemesini durdurur). Bir
  Modbus geçidinin hattında port Modbus/TCP
  konuşur: kaydedilen her istek (master'ın gönderdiği unit, PDU) aynı oturuma ve işleme giden
  yanıtla eşleşir; yanıtı olmayan bir istek (çevrimdışı bir unit, bir yayın, bir zaman aşımı)
  yanıtsız kalır; bir istemcinin isteği kaydedilen yanıtı kendi işlem numarasıyla alır, bir
  yayın yazması kendi yankısını (geçidin yanıtladığı gibi), hiç kaydedilmemiş bir istek 0x0B
  istisnası alır.
- **Port.** Etkin ve kendisi dinleyen bir eşleme (bir TCP sunucusu, sabit yanıt adresi
  olmayan bir UDP eşlemesi): oynatma onun gibi dinler (bağlandığı adres, ikisini de alıyorsa
  IPv4 ve IPv6, izin verilen istemci IP'leri, bir TCP sunucusunun TLS sertifikası). Kendisi
  dinlemeyen bir eşleme (dışarı bağlanan, yanıt adresi olan bir UDP eşlemesi, seriden seriye
  bir köprü, devre dışı bir eşleme) ve silinmiş bir eşlemenin geçmişi (bir yönetici silene
  kadar kalır): **yalnızca 127.0.0.1**. Her iki durumda da bir yönetici bunun yerine izin
  verilen istemci IP'leriyle birlikte bir dinleme adresi verebilir (TLS'li bir eşlemenin
  oynatması TLS'ini korur). Oynatma; boşta kalma süresi boyunca (varsayılan 10 dakika) hiçbir
  istemci bağlı değilse, süre sınırında (varsayılan 1 saat, en çok 24 saat), eşlemesi
  silinince, etkinleştirilince ya da devre dışı bırakılınca veya dinlediği yer değişince
  (adres, izin verilen istemci IP'leri, TLS), portuna bir eşleme konunca, hattın geçmişi
  silinince ve geçmişte oynattığının başı artık kalmayınca (daha küçük bir boyut ya da
  dönen geçmiş) kapanır: bellekte tuttuğu hiçbir zaman geçmişten uzun yaşamaz. *Port* 0 boştaki herhangi bir portu alır; web
  arayüzünün, bir port havuzunun, bir CAN hattının bir hizmetinin, başka bir eşlemenin ya
  da başka bir oynatmanın portu geri çevrilir.
- **Nereden:** bir eşlemenin Geçmiş sekmesindeki Oynatma kutusu (oradan bir oturum ya da
  gösterilen aralık oynatılabilir) ve REST API (özellik `history-replay`; başlatmak ve
  durdurmak için operatör anahtarı):
  - `POST /api/v1/history/m-<id>/replay`, gövde `{"from": …, "to": …, "session": 3,
    "mode": "timed", "speed": 1, "loop": false, "port": 0, "idle_s": 600, "max_s": 3600}`
    (hepsi isteğe bağlı; zamanlar RFC 3339 ya da epoch ns; `mode` `timed` ya da `reply`;
    bir yönetici anahtarı `"bind"` ve `"allowed"` ekleyebilir): 201 oynatma, `port` ve
    `address` ile; 400 geçersiz, 403 yönetici anahtarı olmadan `bind`, 404 böyle bir eşleme
    yok, 409 `busy`, `empty` (orada oynatılacak bir şey yok), `port`;
  - `GET /api/v1/replays` (`?line=m-<id>`): çalışan ve biten son 50 oynatma (izleyici
    anahtarı port ve adres almaz); `GET /api/v1/replays/{id}`: biri, her istemcinin
    ilerlemesiyle; `POST /api/v1/replays/{id}/stop`: durdurur.
- **Kayıt:** denetim kaydında `replay_start` (adresiyle), `replay_stop` (kullanıcıyla) ve
  `replay_end` (boşta kalma, süre sınırı, eşleme silindi ya da değişti, portunu bir eşleme
  kullanıyor, oynattığı geçmiş kısmı silindi, geçmiş temizlendi ya da silindi); hattın kendi
  geçmişinde port, adresi ve istemcilerin adresleri olmadan `replay-start`, `replay-client`,
  `replay-end` (geçmişi izleyiciler de okur; istemcilerin adresleri uygulama günlüğündedir).

## Konsol komutları ve diziler

Bir eşlemenin konsolunun (**Konsol**) yanındaki **Komutlar** paneli, tarayıcıda değil
**sunucuda** çalışan komutları ve dizileri tutar: sayfayı kapatmak bir diziyi durdurmaz, REST
API de aynılarını çalıştırır. Operator ve admin'ler bu paneli cihaza yazan bir konsolda
(salt okunur olmayan, Modbus gateway olmayan bir ağ eşlemesi) görür; viewer'lar cihaza
yazamadığı için komutları yoktur.

![Bir konsolun Komutlar paneli: gönderilmiş kayıtlı bir komut ve çalıştırılmış "Set network address" dizisi, adımları işlerde](../screenshots/tr/13-console-commands.png)

**Üç liste** `config.json`'da tutulur (`console_library`; hemen yazılır, canlı bir ayar
değildir: yeniden başlatma, *Varsayılana dön* ya da yeniden yükleme bir komutu geri almaz):

| Liste | Kim görür | Kim düzenler |
|---|---|---|
| **Ortak** | her operator ve admin | admin'ler |
| **Bu eşleme** | her operator ve admin | operator ve admin'ler |
| **Benim** | yalnızca o hesap, her tarayıcıdan (ve kişisel erişim token'ları) | o hesap |

Bir hesabı silmek onun listesini, bir eşlemeyi silmek (varsayılan olarak kaydedilince) onun
listesini siler; panodaki **Kopyala** bir eşlemenin listesini kopyasına da kopyalar (ortak ve
kişisel listeler olduğu gibi kalır) — kitaplık bununla 5 MB'ı aşacaksa eşleme komutları
olmadan kopyalanır ve bir uyarı bunu söyler.

**Komut** bir tıkla metin (satır sonuyla: CR, LF, CR LF ya da hiçbiri), hex baytlar ya da bir
tuş gönderir — Ctrl-A … Ctrl-Z, Esc, Enter, Tab, Backspace, Delete, Space ya da **BREAK**
(seri BREAK). *Şu sıklıkla tekrarla* ile her N saniyede (0,1 ile 86400 arası), başlarken
seçilen süre boyunca gönderilir — söylenmezse 1 saat, en fazla 24 saat, isteğe bağlı olarak en
fazla belli bir sayıda; iş ne zaman biteceğini gösterir — ya da düğmesine yeniden tıklanınca,
iş durdurulunca, eşleme durunca ya da kullanıcısının o eşlemedeki son konsolu kapandıktan
birkaç saniye sonra durur. Komut her istemci gibi yazar: portu tutmaz.

**Dizi** seçenekleri olan bir adım listesidir:
- **gönder**: metin (her satırından sonra satır sonu), hex baytlar ya da bir tuş;
- **bekle**: bir metin ya da düzenli ifade, zaman aşımı içinde (varsayılanı *Bekleme zaman
  aşımı*); bekleme, cihazın son gönderimden ya da son eşleşmeden sonra gönderdiğine bakar;
- **doğrula**: bir metin ya da düzenli ifade, zaman aşımı içinde cihazın son gönderimden beri
  gönderdiklerinde bulunmalı (bir beklemenin eşleştirdiği de olabilir);
- **bekle (süre)**: N saniye;
- **Cihaz bunları gönderirse dur**: geldiğinde çalışmakta olan adımı başarısız kılan metinler
  ya da düzenli ifadeler (başında `re:`; `Unknown command`, `## Error`);
- **hız ayarı**: her karakterden ve her satırdan sonra bir bekleme; tam hızda karakter
  kaçıran cihazlar için;
- **yankı denetimi**: bir satırın sonu gitmeden önce cihaz satırı gönderildiği gibi
  yankılamış olmalı; yanlış yankı backspace'lerle silinir ve satır bir kez daha gönderilir,
  yine yanlışsa adım başarısız olur (komut hiç çalışmamıştır);
- **parametreler**: bir gönderme, bekleme ya da doğrulamadaki `{ipaddr}` dizi çalışırken
  sorulur (metin, tam sayı, IPv4 ya da MAC adresi, hex rakamlar ya da bir listeden biri;
  değerin uyması gereken isteğe bağlı bir desen; bir varsayılan). Bir değer kontrol
  karakteri içeremez (böylece ikinci bir komut ekleyemez) ve düzenli ifadede harfiyen
  eşleşir. *Önizleme* her adımı değerler yerleştirilmiş olarak, gönderileceği gibi gösterir.

Düzenleyicide her adım ve her parametre için bir satır, bir de öğenin **JSON**'u vardır
(başka yere ya da REST API'ye kopyalamak için). Bir U-Boot örneği:

```json
{"kind": "sequence", "name": "IP adresini ayarla", "echo": true,
 "errors": [{"text": "Unknown command"}, {"regex": "## Error.*"}],
 "params": [{"name": "ipaddr", "kind": "ipv4"}],
 "steps": [{"type": "wait", "text": "Hit any key to stop autoboot", "timeout_s": 30},
           {"type": "send", "key": "space"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "setenv ipaddr {ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "printenv ipaddr"},
           {"type": "verify", "text": "ipaddr={ipaddr}"},
           {"type": "wait", "text": "=> "},
           {"type": "send", "text": "saveenv"},
           {"type": "verify", "text": "OK", "timeout_s": 10}]}
```

Bir öğe en fazla 1 MB (JSON'u), üç liste birlikte en fazla 5 MB olabilir; fazlası bir
mesajla reddedilir (413). Kitaplığı küçülten bir değişiklik her zaman kaydedilir (elle bir
düzenlemeden ya da geri yüklenen bir yedekten gelen 5 MB'tan büyük bir kitaplık
temizlenebilir).

**Düzenli ifadeler** (beklemeler, doğrulamalar, hata desenleri, parametre desenleri)
ser2netweb'in kendi sürecinde değil, ayrı bir işçi süreçte derlenir ve çalışır: birinin
derlenmesi 250 ms, her eşleştirme 100 ms işlemci zamanı alabilir ve bir dizinin ifadeleri
toplamda en fazla 64 KB olabilir. Bir öğe kaydedilirken ifadeleri deneme metinlerinde denenir
ve geçerli olmayan ya da çok yavaş olan (`(a+)+b`, `(\w+\s?)+=> $` …) bir mesajla reddedilir;
önizleme ya da çalıştırma geçerli olmayan bir ifadeyi ve deseni çok uzun süren bir parametre
değerini reddeder, cihazın çıktısında çok uzun süren bir bekleme, doğrulama ya da hata deseni
de adımını başarısız kılar (*bir düzenli ifade cihazın çıktısında çok yavaş kaldı ya da
geçerli değil*). İşçi süreç sona erer ya da başlatılamazsa adım *düzenli ifadeler
çalıştırılamadı* ile başarısız olur. Cihazın çıktısı büyüdükçe bir bekleme, son baktığı yerin
8 KB öncesinden yeniden bakar; süresi dolunca başladığı yerden beri gelen her şeye bir kez
daha bakar, böylece parça parça gelen 8 KB'tan uzun bir eşleşme o zaman, zaman aşımının
sonunda bulunur.

**Bir dizi çalışırken cihaza yalnızca o yazar** (dosya aktarımı da). Başlatma bölmesi şu an
başka kimlerin yazabileceğini listeler; bu sırada TCP ve UDP istemcilerinin, web
konsollarının ve yoklama metninin gönderdiği atılır, bir MQTT yazması (`<base topic>/tx`)
`…/tx/result`'ta `error: … holds the serial port` ile reddedilir, seri BREAK ve hat
ayarlarını (baud hızı, parite, akış kontrolü, DTR / RTS) değiştiren bir RFC 2217 isteği
uygulanmaz (salt okunur bir eşlemedeki gibi yanıtlanır), bir port havuzu yeni istemcilerini
diğer eşlemelere verir ve bu arada başlatılan bir komut ya da dizi reddedilir (REST: işin
kimliğiyle 409 `busy`). Bir istemcinin ayrılışının hatta geri koyduğu şeyler — bir RFC 2217
istemcisinin ayarları (*bağlantı kesilince geri yükle*), açık bıraktığı bir BREAK — ve
eşlemenin kendi kapanış metni (son istemci ayrıldı) ile açılış metni (port yeniden açıldı) iş
bitene ve son baytları porttan çıkana kadar bekler, sonra geldikleri sırayla gider (kapanış
metni yalnızca bu arada bir istemci geri gelmediyse); böylece iş hattı başladığı gibi tutar;
hemen ardından başlatılan bir iş de bunu bekler.
Cihazın gönderdiğini herkes almayı sürdürür. İşin sonucu atılanı ya da reddedileni kaynağına
göre sayar. (Sparkplug
yazmaları olan tek eşleme türü Modbus gateway'dir; orada dizi çalışmaz.)

**İşler:** panel eşlemenin işlerini durumuyla (sırada, çalışıyor, bitti, başarısız,
durduruldu, yarıda kaldı), çalışan adımı, her adımın sonucunu (biri nerede ve neden başarısız
oldu: zaman aşımı, hiçbir şey bulamayan bir doğrulama, yanlış yankı, bir hata metni, açık
olmayan port, duran eşleme) ve **Döküm**'ü gösterir: gönderilen ve alınanlar, zamanlarıyla,
bir metin dosyası olarak. Çalışan bir iş dökümünün son 1 MB'ını bellekte tutar; bitince
sonucu ve dökümü veri klasöründeki `jobs/` altına (gzip) yazılır ve yeniden başlatmalardan
sonra da tutulur: son 500 iş ya da 200 MB, hangisi önce dolarsa, en eskiler önce gider.
ser2netweb durduğunda (çökme, elektrik kesintisi) çalışmakta olan bir iş sonraki açılışta
*yarıda kaldı* olarak listelenir (dökümü kaybolur). Duran ya da yeniden başlayan bir eşleme
işlerini bitirir; tekrarlanan bir komut, onu başlatan artık yazamadığında da biter (hesap
silindi ya da viewer yapıldı, REST token'ı silindi ya da süresi doldu, başlatıldığı kişisel
erişim token'ı silindi, süresi doldu ya da tümüyle kapatıldı, açık erişim kapatıldı).
Dökümler ve parametrelerin değerleri olduğu gibi tutulur — bir dizinin yazdığı parola da dahil
hiçbir şey maskelenmez — trace'lerde ve trafik geçmişinde olduğu gibi: onları okuyabilen
(operator ve admin'ler) görür. İş listesi her işi her operatöre gösterir, birinin kişisel
listesindeki bir dizinin adımlarını da (hex görünümü onlara gönderileni zaten gösterir):
kişisel liste tanımı o hesaba saklar, bir çalıştırmanın gönderdiğini değil.

**Birden çok eşlemede:** *Birden çok eşleme…* kayıtlı bir diziyi seçilen eşlemelerde aynı anda
(aynı anda 32, en fazla 256) her birinin kendi değerleriyle çalıştırır: değerleri tabloya yaz
ya da tabloyu dolduran bir CSV yapıştır ya da yükle (`mapping` — eşlemenin kimliği ya da adı —
ve parametrelerle bir başlık satırı, her eşleme için bir satır; UTF-8: bir tablonun CSV'sini
*CSV UTF-8* olarak kaydet, yoksa adlardaki Türkçe harfler bozulur). Her satır önce denetlenir;
yanlış bir satır bütün çalıştırmayı reddeder. Sonuçta her eşleme için bir satır vardır:
bitti, ya da durduğu adım ve nedeni.

**Dosya gönder:** *Dosya gönder…* en fazla 64 MB'lık bir dosyayı **XMODEM** (128 baytlık
bloklar, alıcının istediği gibi sağlama toplamı ya da CRC-16), **XMODEM-1K** (1024 baytlık
bloklar, CRC-16) ya da **YMODEM** (önce dosyanın adı ve boyutu; bir toplu gönderimde birden
çok dosya) ile gönderir. Önce cihazda alıcıyı başlat (U-Boot: `loadx`, `loady`; sonra dosyayı
bekler): aktarım onu 60 sn bekler. Alıcının reddettiği ya da yanıtlamadığı bir blok yeniden
gönderilir (en çok 10 kez) — yalnızca bir NAK ya da yanıt gelmemesi yeniden gönderir, başka
her bayt (ilk bloğun üstünden geçen bir alıcı "C"'si, hat gürültüsü) atlanır, iki kez giden
bir blok onaylandığında öbür kopyasının yanıtı (üstünden geçen bir başlangıç NAK'ı, zaman
aşımının hemen ardından gelen bir onay) — bloğun hattaki süresi artı 0,25 sn — beklenip atılır,
böylece hiçbir yanıt sonraki bloğun yanıtı sanılmaz (bu, elindeki bir bloğa hemen yanıt veren
bir alıcı varsayar: U-Boot'un `loadx` / `loady`'si, `rx` / `rb` ve yaygın önyükleyiciler
öyledir); aktarım ancak alıcı her bloğu ve sonu onayladığında *bitti* olur; **Durdur** onu iptal eder (alıcıya CAN
CAN), iptal eden bir alıcı da. İkili bir dosyanın baytlarını kaybettiren bir hat — XON/XOFF
akış kontrolü, 8'den az veri biti — dosya yüklenmeden önce reddedilir. İlerleme işte görünür;
yüklenen dosya gönderilince silinir (bu arada veri klasöründeki `transfers/` onu tutar; tek bir
dosya doğrudan oraya gider, bir YMODEM toplu gönderiminin dosyaları önce sistemin geçici
klasöründen geçer).

**Denetim kaydı:** her çalıştırma ve aktarım başlarken ve biterken kim, eşleme, komut ya da
dizi, değerler ve sonuçla kaydedilir (`console_run`, `console_run_end`, `console_repeat`,
`console_transfer`, `console_bulk`, `console_job_stop`, `console_library_add` / `_update` /
`_delete`; REST API'ninkiler başında `api_` ile); bir işin portu tuttuğunu eşlemenin logu
söyler. Özellik geliştirenler için: `ser2netweb/sequences/`, adım motorunu, işleri ve yazma
kilidini yeniden kullanılabilir bir API olarak belgeler.

## Değişiklik geçmişi

`config.json`'a kaydedilen her değişiklik dosyayı bir yapılandırma yedeği olarak saklar (en
yeni 50 tanesi; *Saklama süresi* ayarlıysa daha eskileri silinir, en yeni 5'i hiçbir zaman;
bunların yanında bir adminin koruduğu sürümler de kalır): her biri varsayılanların bir
**sürümüdür**. **Değişiklik geçmişi** (Ayarlar → *Değişiklik
geçmişi*, bir eşlemenin formu, bir CAN hattının sayfası) onları en yeniden eskiye listeler;
yanlarında **Canlı** (şu an çalışan, [canlı değişikliklerle](#canlı-ve-varsayılan-ayarlar)
birlikte) ve **Varsayılan** (`config.json`'daki, yeniden başlatmanın çalıştıracağı) bulunur:

![Değişiklik geçmişi: sürümler, onları kimin yazdığı ve ikisi arasında neyin değiştiği](../screenshots/tr/14-change-history.png)

- **Ne zaman, kim, ne:** her sürümün zamanı (UTC), onu yazan sürüm, bir önceki sürüme göre
  neyin değiştiği (eklenen, silinen ya da değişen her eşleme ve CAN hattı, her ayar bölümü)
  ve onu kimin yazdığı; bu, sürüm yazılırken not edilir (`backups/authors.json`): hesap ve
  yol — web arayüzü (isteğiyle), bir REST API token'ı (adı), başka bir küme düğümü (ve orada
  kimin işlem yaptığı), komut satırı, bir SIGHUP, ser2netweb'in kendisi (açılış, süresi dolan
  bir hesap) ya da ser2netweb dışında düzenlenen `config.json` (bir kaydetme onun yerine
  geçmeden önce saklanan). 3.6.0'dan önce yazılmış bir sürümün yazanı not edilmemiştir:
  onun yerine sürümle aynı saniyeler içinde yazılan denetim kayıtlarını gösterir
  (`mapping_save_default`, `config_backup_restore`, …; giriş, okuma ya da indirme değil).
  Canlı satırı canlı değişikliklerinin denetim kayıtlarını listeler. `config.json`'un yeniden
  yüklenmesi (SIGHUP, `--reload`, *config.json'u yeniden yükle*) uyguladığı dosyayı da bir
  sürüm olarak saklar. Zamanlı bir kaydın başlaması ve bitmesi, başka bir şey değişmediyse
  kendi sürümünü almaz (en yeni sürümü günceller; o sürüm zamanını ve yazanını korur). Elle
  `id`'siz yazılmış bir eşleme türünden, adından, seri port(lar)ından ve ağ portundan
  türetilen bir kimlik alır (bir CAN hattı adından ve adaptöründen; periyodik bir çerçeve
  ya da alarm kuralı içeriğinden): açılışta, yeniden yüklemede, geri yüklenen bir yedekte
  ve geçmişte aynıdır, diğer öğeler düzenlense ya da silinse de; böylece sürümleri aynı
  şekilde karşılaştırılır ve geri yüklenir; bu ayarlardan birini değiştirmek ona başka bir
  kimlik verir. Burada kaydedilen her değişiklik kimlikleri `config.json`'a yazar. Her
  sürümde neyin değiştiği bir kez, arka planda, kısa ömürlü ayrı bir süreçte hesaplanır:
  açılıştan hemen sonra büyük bir yapılandırmanın eski sürümleri birkaç saniye
  *Hesaplanıyor* gösterir. Bu düğümün kimliği
  (`instance_id`) ve oturum anahtarı ayar değildir, fark olarak hiç görünmez.
- **Farklar:** *Ne değişti* bir sürümü bir öncekiyle, *Canlıyla karşılaştır* şu an
  çalışanla karşılaştırır; herhangi iki sürüm de seçilebilir. Eşleme, CAN hattı ve ayar
  bölümü başına farklı olan her ayar iki değeriyle gösterilir (yalnızca bir sürümde olan bir
  eşleme ya da hat için yeni bir eşlemeninkinden farklı olan ayarları). Nesne listeleri
  kimlikleri, kullanıcı adları ya da adlarıyla eşleştirilir (`users[alice].role`,
  `pools[lab].port`), yoksa sırasıyla. Parola, gizli anahtar, anahtar, token, hash ya da
  webhook URL'si hiçbir zaman gösterilmez; ayarlıysa yalnızca `********`. Zamanlı bir kaydın
  bitiş zamanı bir ayar sayılmaz.
- **Bir eşlemenin önyükleyicisi** (3.9.0'dan beri): kart ayarları ve varsayılan ortamı
  ([Önyükleyici ortamı](#önyükleyici-ortamı)) burada, formunda olduğu gibi eşlemenin
  parçasıdır — her değişiklikleri gibi hemen kaydedilir, bu yüzden her değişiklik kendi
  başına bir sürümdür. Alanları eşlemenin altında `bootloader.type`,
  `bootloader.options.<seçenek>` (`bootloader.options.prompt`,
  `bootloader.options.reset.method`, `bootloader.options.autoboot.key`, …),
  `bootloader.custom.<şablon>`, `bootloader.credentials` (tüm gizli bilgileri — durdurma
  metni, Linux parolası, webhook'ların URL'leri ve başlığı — tek bir değer olarak; biri
  ayarlıysa `********`) ve `bootloader.default.profile`, `.mode`, `.ram_addr`,
  `.values.<ad>`, `.expect.<ad>` olarak listelenir; eklenen ya da silinen bir eşleme,
  önyükleyicisinin "yok"tan farklı olduğu yerleri sayar. Yalnızca bir eşlemenin
  önyükleyicisini değiştiren bir sürüm *“…” eşlemesi: önyükleyicisi değişti* gösterir ve o
  eşlemenin kendi geçmişinde (formundaki *Değişiklik geçmişi*) yer alır. O sırada yalnızca
  canlı olan (eklenmiş, henüz varsayılan olarak kaydedilmemiş) bir eşleme için ayarlanan
  kart, o eşlemenin altında, şimdiki adıyla gösterilir. **Önyükleyici profilleri** ayar
  bölümü (`bootenv`) profilleri ve sıfırlama kuyruğunu tutar (adminler). 3.8.0'dan önce
  yazılmış bir sürüm, 3.8.0 yükseltmesinin ondan yaptığı kart ayarlarıyla okunur:
  profillerinin ayarlarından, eşlemenin önyükleyicisi kullanılmışsa da U-Boot. Hangilerinin
  kullanıldığı: ondan sonra 3.8.0 ya da daha yeni bir sürümün yazdığı ilk sürüm
  yükseltmenin açılış kaydıysa (ser2netweb'in kendisinin açılışta yazdığı not edilmişse; bir
  geri dönüş ve yeni bir yükseltmeden sonra o yükseltmeninki), onun yerleşik ayarlı U-Boot
  verdikleri, bir de önyükleyicisi o ilk sürümden önceye tarihli bir iz (anlık görüntü, iş,
  güç açma isteği) bırakmış olanlar — kaydedecek bir şeyi olmayan bir yükseltme iz bırakmaz,
  böylece ondan sonraki ilk değişiklik olduğu gibi bir değişiklik olarak görünür; 3.8.0 ya da
  daha yeni hiçbir sürüm yoksa önyükleyicinin veri klasöründe bıraktıkları, 3.8.0'ın okuduğu
  gibi. Böylece yükseltme hiçbir kartı eklenmiş göstermez ve böyle bir sürümden geri
  yükleme bunları getirir. 3.8.0'dan önce yazılmış korunan bir sürüm, korunduğunda
  hangilerinin kullanıldığını işaretiyle birlikte not eder (`backups/kept.json`'da
  `upgrade_used`); böylece yükseltmenin kaydı budansa ya da silinse de aynı biçimde okunur,
  listelenir ve geri yüklenir.
- **Bir eşlemeyi ya da CAN hattını geri yüklemek:** *O hâline geri yükle* onu soldaki
  sürümdeki hâline döndürür. Bu her düzenleme gibi bir düzenlemedir: **canlıdır**
  (*Varsayılan olarak kaydet* yeniden başlatmadan sonra da korur), bir düzenleme gibi
  denetlenir (ser2netweb'in kendi portları, başka bir açık eşlemenin kullandığı seri port,
  MQTT istemci kimlikleri ve konuları, bir CAN hattının portları; reddedilirse hiçbir şey
  değişmez), hemen uygulanır ve denetim kaydına yazılır (`mapping_restore`,
  `can_bus_restore`; REST API'ninkiler başında `api_` ile). O zamandan beri silinmiş bir
  eşleme ya da hat yeni olarak, o sürümdeki komşusunun ardına geri gelir. Çalışıp
  çalışmadığı şu anki gibi kalır (başlatma ve durdurma, bir kaydın bitiş zamanı gibi
  canlıdır); geri gelen biri o sürümdeki gibi çalışır. **Gizli bilgiler, hesaplar ve
  token'lar bu yolla asla geri yüklenmez:** gizli alanlar (MQTT ve TLS anahtar parolaları)
  eski sürümden değil, mevcut eşlemeden ya da hattan — canlı olandan, yoksa varsayılandan
  (yalnızca canlıda silinmişse) — alınır, o da yalnızca sürüm aynı uç noktayı kullanıyorsa
  (MQTT broker'ının adresi, portu, kullanıcısı, TLS'i, ad denetimi ve CA dosyası; istemci
  anahtarı; TLS anahtar dosyası): başka bir broker'a bağlanan ya da onu daha az denetleyen
  bir sürümü geri yüklemek, mevcut parolayı oraya göndermek yerine parolayı boş bırakır. Geri
  yüklenen bir CAN hattı şu an göndermediği hiçbir şeyi kendiliğinden göndermez; buna
  yalnızca ayarlarına değil, hattın şu an ne yaptığına bakılarak karar verilir: şu an açık
  olan listen-only ve loopback açık kalır; sürümde açık olup hattın şu an tam öyle
  (aynı tanımlayıcı, veri ve aralıkla) göndermediği periyodik bir çerçeve (elle durdurulmuş
  biri ya da aynı kimlikli başka bir çerçeve) kapalı gelir — hat şu an kendi çerçevelerinden
  hiçbirini göndermiyorsa (durmuş, listen-only, gönderim kapalı), canlı ayarlarda tam öyle
  açık olan olduğu gibi kalır; rest-bus simülasyonunun hatla birlikte başlaması, simülasyon
  şu an çalışmıyorsa ve geri yükleme onu başlatacaksa kapalı gelir; gönderimin kendisi şu an
  kapalıysa kapalı kalır. Biri onları sayfasında yeniden başlatır; sayfa hangilerinin
  olduğunu geri yüklemeden önce ve sonra söyler (REST yanıtında `transmit_off`). Yeni olarak
  geri gelende boş kalırlar. Sayfa (geri
  yüklemeden önce ve sonra) ile REST yanıtı (`secrets_missing`: alan ve neden: `none` ya da
  farklı ayarlarla `endpoint`) doldurulması gereken alanları söyler. Bir CAN hattının artık saklanmayan veritabanı dosyaları dışarıda bırakılır
  (bildirim onları sayar). Bütün bir yapılandırmayı hesaplarıyla geri getirmek için Ayarlar
  → *Yapılandırma yedekleri*'ni kullan (adminler).
- **Bir sürümü korumak:** bir admin, satırındaki **Koru…** ile bir sürümü kalıcı olarak
  korur: tek satırlık, en fazla 200 karakterlik bir not (isteğe bağlı) ve *Bu sürümü koru*.
  Korunan bir sürüm ne 50 sürüm sınırıyla ne de *Saklama süresi* ile silinir ve ikisine de
  sayılmaz (yanında 50 başka sürüm, *Saklama süresi* ayarlıysa en yeni 5 başka sürüm de
  kalır); **Korumayı kaldır** ile koruması kaldırılana kadar Ayarlar → *Yapılandırma
  yedekleri* onu silmez (*Tüm yedekleri sil* onu bırakır); **Notu düzenle…** notunu
  değiştirir. En fazla 10 sürüm korunur: biri daha, başka birinin koruması kaldırılana kadar
  reddedilir. Not düz metindir: satır sonu, kontrol ya da biçim karakteri (bir bidi
  yön değiştirici ya da sıfır genişlikli boşluk gibi) içeremez. Liste onu notuyla birlikte
  *korunuyor* olarak işaretler — her rol için, izleyiciler de görür —; operatörler ve
  adminler onu kimin ne zaman koruduğunu da görür. Silinmiş bir hesabı yedeklerden çıkarmak
  (*Yedeklerden çıkar*; yalnızca korunan bir sürümün *koruyan* bilgisinde kalmış bir adı da
  sunar) sürümü korunur hâlde bırakır ve o hesabın adını koruyan bilgisinden çıkarır (not
  yazıldığı gibi kalır); en yeni sürüm korunduktan hemen sonra bir başlatma ya da durdurma,
  korunan sürümü güncellemek yerine kendi sürümünü yazar. İşaretler `backups/kept.json`'da
  saklanır (`{"<yedek>": {"note", "by", "time"}}`, `authors.json`'un yanında); korumak ve
  korumayı kaldırmak denetim kaydına yazılır (`config_version_keep`,
  `config_version_release`; REST API'ninkiler başında `api_` ile). Okunamayan bir
  `kept.json` (elle düzenlenip bozulmuş, izinleri yüzünden) asla "hiçbiri korunmuyor"
  sayılmaz: düzeltilene ya da kaldırılana kadar hiçbir yedek budanmaz ya da silinmez —
  `backups/` o zamana kadar her değişiklikle büyür —; korumak, korumayı kaldırmak ve
  *Yedeklerden çıkar* reddedilir, `all.log`'a bir WARNING yazılır, Değişiklik geçmişi
  sayfası ve Ayarlar → *Yapılandırma yedekleri* adminlere bildirir (REST API:
  `GET /config/versions` içinde `"kept_unreadable": true`). 3.8.0'dan önce yazılmış bir
  sürümü korumak, yükseltmenin önyükleyicileri nasıl kurduğunu da not eder (yukarıda
  3.8.0'dan önce yazılmış sürüm); yükseltmenin kaydı okunamadığı sürece reddedilir (yeniden
  dene; REST API: `409` `unreadable`). 3.9.0'dan önceki bir
  sürüm işaretleri yok sayar: korunan bir sürümü de diğerleri gibi budar ve siler
  ([Yapılandırma & durum dosyaları](#yapılandırma--durum-dosyaları) içinde *Eski bir sürüme
  dönmek*).
- **Kim neyi görür:** her rol sayfayı açar. İzleyiciler sürümleri ve eşlemelerin, CAN
  hatlarının ve port havuzlarının hangi ayarlarının farklı olduğunu görür — web sayfasında
  değerler olmadan, çünkü bir eşlemenin formunu yalnızca operatörler açar; bir izleyici REST
  token'ı, bir eşlemeyi `GET` ile okuduğu gibi değerleri gizli bilgiler maskelenmiş olarak
  alır; operatörler ayrıca değerleri ve her sürümü kimin yazdığını
  (hesap, yol, zaman) görür ve eşlemeleri geri yükler; adminler diğer ayar bölümlerini de
  (hesaplar, token'lar, giriş, küme, bildirimler, güncellemeler: farkları, gizli bilgiler
  maskelenmiş; diğerleri yalnızca sayılarını görür), her yazanın isteğini ve adresini (ve
  denetim kayıtlarının ayrıntısını) görür ve CAN hatlarını geri yükler, çünkü hatların
  düzenlemeleri admin ister. Bir eşlemenin önyükleyicisi operatörlere ve adminlere
  gösterilir (gizli bilgiler maskelenmiş); izleyiciler ondan hiçbir şey görmez — ne
  alanlarını ne de yalnızca önyükleyicisi değiştiğinde eşlemeyi değişmiş olarak (ya da
  geçmişinde bir sürüm olarak).
- **Geri yükleme ve önyükleyici** (3.9.0'dan beri): bir **adminin** bir eşlemeyi *O hâline
  geri yükle*'mesi kart ayarlarını ve varsayılan ortamını da sürümdeki hâline döndürür
  (sürümde yoksa *yok* türü ve varsayılan ortamsız olarak da). Bu kısım eşlemeyle aynı
  değişiklikte hemen `config.json`'a kaydedilir (kaydetme başarısız olursa hiçbir şey
  değişmez) ve onunla birlikte denetim kaydına yazılır (`mapping_restore`: "…, its
  bootloader too (…; saved)"). **Gizli bilgileri asla sürümden alınmaz:** mevcut olanlar
  kalır; sürümde ayarlı olup şu an boş olanlar sayılır (eşleme → **Düzenle** →
  **Önyükleyici**'de doldurulur); URL'leri şu an ayarlı olmayan bir webhook sıfırlaması
  *yok* olarak gelir. Kart ayarları ve varsayılan ortam **her biri kendi başına** geri
  gelir: bu sürümün kullanamadığı kart ayarları (daha yeni bir sürümünkiler) olduğu gibi
  kalır; varsayılan ortam formda kaydedilirken olduğu gibi denetlenir — değerleri profilinin
  şimdiki hâline, profilinin türü eşlemenin geri yüklemeden sonraki kartına göre — ve bu
  başarısız olursa olduğu gibi kalır, bildirim nedenini söyler. Artık var olmayan bir
  profili gösteren varsayılan ortam olduğu gibi geri gelir (onu kullanan bir iş bunu
  bildirir) ve bildirim onu adıyla söyler. Bir **operatörün** geri yüklemesi önyükleyiciyi
  olduğu gibi bırakır, çünkü onu yalnızca adminler değiştirir (bir adminin geri yüklemesi
  hiçbir şeyi değiştirmeyecekse sayfa bunu söyler); sayfa geri yüklemeden önce
  önyükleyiciye ne olacağını, sonra da ne olduğunu söyler.
- **REST API** (`features` içinde `change-history`): `GET /api/v1/config/versions`,
  `GET /api/v1/config/diff?from=<sürüm>&to=<sürüm>`, `POST /api/v1/config/restore`; bir
  sürümü korumak (`config-keep`): `PUT` / `DELETE /api/v1/config/versions/<yedek>/keep`
  ([REST API](#rest-api)); önyükleyici kısmı: `change-history-bootloader`.

## Trafik içeriği uyarıları

Bir eşleme kendi trafiğinde bir metni, bir düzenli ifadeyi ya da hex baytları izleyebilir:
eşleme formundaki **İçerik uyarıları** (en fazla 20 kural; REST API'de
`options.content_rules`). Bir eşleşme eşlemenin log'una (ve `all.log`'a) yazılır ve o olay
Ayarlar → *Bildirimler*'de işaretliyse kısa bir alıntıyla **Trafik içeriği eşleşti**
(`content_match`) bildirimi olarak gönderilir. 3.6.1'den beri her eşleşme, hattın trafik
geçmişinde de eşleştiği trafiğin zamanında bir `content-match` olayıdır (kural ve yön,
alıntısız: 10 saniyede kural başına en fazla 10; bkz. [Seri ve ağ hatlarının trafik
geçmişi](#seri-ve-ağ-hatlarının-trafik-geçmişi), hat olayları). CAN hatlarının kendi alarmları vardır ([CAN hatları](#can-hatları)).

- **Bir kural:** bir ad (boşsa bildirim onu deseniyle adlandırır), eşleşme türü — **Metin**
  (metin olduğu gibi, büyük/küçük harf fark eder), **Düzenli ifade** (Python sözdizimi; başa
  `(?i)` büyük/küçük harfi yok sayar) ya da **Hex baytlar** (`02 FF 10`, `02:ff:10`,
  `0x02 0xFF`, `02ff10`; en fazla 64 bayt) —, nereye bakılacağı (**Cihazın gönderdikleri**,
  **Cihaza gönderilenler** — bir istemci, web konsolu, MQTT ya da sorgu dizesi — veya
  **İki yön**; seriden seriye bir köprüde cihaz A portudur: A portunun ve B portunun
  gönderdikleri), **En sık bildirim aralığı** (1–86400 saniye, varsayılan 60) ve bir
  **Açık** kutusu. Bir metin ya da düzenli ifade en fazla 256 karakterdir (bir hex desen en
  fazla 320).
- **Nasıl eşleşir:** metin ve düzenli ifadeler, eşlemenin *Konsol metin kodlaması* ile
  çözülen trafikte (çözülemeyen baytlar `�` olarak okunur) satır satır eşleştirilir: bir CR
  ya da LF satırı bitirir, yani `^` ve `$` bir satırın başı ve sonudur ve hiçbir eşleşme iki
  satıra yayılmaz. Bir satır tamamlandığında, yani satır sonu geldiğinde aranır. Cihazın
  gönderdikleri ayrıca bir saniye yeni trafik gelmezse de aranır (satır sonu olmayan bir
  istem, `login:` gibi, böyle bulunur); cihaza gönderilenler 5 saniye yeni trafik gelmezse
  (yazarken verilen bir aranın ötesinde: yazılan bir komut Enter'da aranır, ama MQTT ya da
  sorgu dizesiyle satır sonu olmadan gönderilen bir komut da bulunur; seriden seriye bir
  köprüde iki port da cihazdır ve 1 saniyelik bakışı alır). Aralar monoton saatle ölçülür:
  sistem saatinin bir sıçraması hiçbir şeyi değiştirmez. Yazılan bir komutu en iyi *Cihaza
  gönderilenler* kuralı yakalar: cihazın yankısı cihazın gönderdiğidir ve bir *İki yön*
  kuralı onu yazarken verilen bir arada görebilir. Bir satır hâlâ gelirken asla aranmaz;
  yani `OK$`, `status OK, but degraded` satırının `status OK` kısmıyla eşleşmez ve
  `TEMP=(\d+)` `TEMP=1` değil `TEMP=123` bildirir. Cihazın ortasında bir saniyeden uzun
  duraklayan bir satırı duraklamada aranır: duraklamaya kadar uzanan bir eşleşme o zaman
  sayılır (alıntısı satırı duraklamaya kadar gösterir) ve satır sürünce yeniden sayılmaz;
  her geçiş bir kez sayılır. 4096 karakteri aşan bir satır gelirken parça parça aranır. Bir
  düzenli ifade bir aramada en fazla 1024 karakter okur: daha uzun bir satır 512 karakter
  arayla 1024 karakterlik pencerelerde aranır, her pencere satırın çevresindeki birkaç
  karakteri de görür (böylece `\b` ve geriye bakış pencere kenarında da çalışır) ve 512
  karaktere kadar bir eşleşme satırın her yerinde bulunur. Hex baytlar ham baytlarda
  eşleştirilir, her geçişi bir kez. Birkaç okumaya bölünerek gelen bir desen de bulunur.
  Eşleştirme kendi iş parçacığında çalışır ve gelenleri saniyede en fazla on kez okur; metin
  ve hex kuralları her toplu işi Python'un metin aramasının C koduyla arar (uzunluğu sınırlı
  bir desen için trafikle orantılı), böylece iş parçacığı ser2netweb'in geri kalanına
  işlemcideki payını bırakır (testlerde 1 MB'lık bir birikim üzerindeki 20 metin kuralı olay
  döngüsünün ağ gidiş-dönüşlerini olağan sürelerinin yaklaşık 1,5 katı içinde tuttu).
  Yetişemezse (bir eşleme için 1 MB'tan fazlası beklerse) gerisi atlanır, eşlemenin log'u
  kaç baytın bakılmadan geçtiğini söyler ve o boşluğun iki yanındaki baytlardan eşleşme
  çıkmaz (iki yönün de yarım kalan satırları önce aranır; eşleme yeniden başlarken de).
- **Düzenli ifadeler kendi süreçlerinde çalışır:** Python'un düzenli ifadelerinin süre sınırı
  yoktur ve biri satırla hiç orantısız uzun sürebilir. Bu yüzden ser2netweb'in, bir
  eşlemenin düzenli ifade kuralı olduğu sürece başlattığı ayrı bir süreçte çalışırlar;
  süreci kendi iş parçacığı parça parça besler, eşlemeler sırayla: bir eşlemenin
  birikimindeki yavaş bir ifade ne metin ve hex kurallarını ne de, bir parçadan fazla,
  diğer eşlemelerin düzenli ifadelerini bekletir (bir eşlemenin düzenli ifadelerini 1 MB'tan
  fazlası beklerse o kısım onlarca aranmaz ve log'u ne kadar olduğunu söyler); kuyruktaki bir
  parça o anda eşlemenin sahip olduğu kurallarla aranır (eşleme kapatılmışsa hiçbiriyle).
  Oradaki her arama (1024 karaktere kadar satırlar birlikte ya da daha uzun bir satırın 1024
  karakteri) 100 ms işlemci süresi alabilir. Birlikte aranıp daha uzun süren satırlar tek
  tek yeniden aranır; kendi araması daha uzun süren bir satır (ya da pencere) durdurulur ve
  atlanır, kuralın diğer satırları aranır ve eşlemenin log'u bunu söyler; bir toplu işte
  böyle üç aramadan sonra toplu işin geri kalanı o kural için aranmaz (log ne kadar olduğunu
  söyler). Bir satıra daha önceki bir bakışın aradığı yer yeniden aranmaz. Böyle bir arama
  olan toplu iş bir ihlaldir, ama bir satır, kaç kez bakılırsa bakılsın tek bir ihlal verir;
  10 dakika içinde üç ihlali olan bir kural **kapatılır**: eşlemede devre dışı olarak
  yazılır (canlıda ve `config.json`'daki varsayılanında, yani yeniden başlatmadan sonra da
  kapalı kalır), ne zaman ve neden kapatıldığıyla birlikte (`disabled_reason`, formda
  gösterilir: *ser2netweb tarafından kapatıldı: …*); eşlemenin log'u bunu söyler ve
  **İçerik kuralı kapatıldı** (`content_rule_off`; *Trafik içeriği eşleşti* işaretli olan
  yerlere de gönderilir) bildirimi kuralı ve nedeni verir. Linux ve macOS'ta bir işlemci
  süresi zamanlayıcısı böyle bir aramayı 100 ms'de durdurur ve yalnızca bu sayılır: meşgul
  ya da uyku kipine geçmiş bir makinenin beklettiği süreç kuralın suçu değildir (toplu işi
  yeni bir süreçte bir kez daha denenir, sonra atlanır ve log bunu söyler). Böyle bir
  zamanlayıcının olmadığı yerde (Windows) 5 saniye boyunca yanıt vermeyen bir arama süreci
  sonlandırır; kural yeni bir süreçte bir kez daha denenir ve süreç işlemciyi meşgul ederken
  yine takılırsa bu üç kezden biri sayılır (makinenin beklettiği bir süreç yukarıdaki gibi
  atlanır). Toplu işin diğer kuralları yeni bir süreçte, başlaması ne kadar sürerse
  beklenerek, çalışır ve içindekini bulur.
  Her iki durumda da diğer kurallar, veri ve web arayüzü devam eder. Düzenli ifade kuralı
  kalmadığında (ya da ser2netweb durduğunda) süreç kendiliğinden kapanır; standalone bir
  sürümün süreci programın açtığı dosyalardan çalışır, onları yeniden açmaz. İfadesi düzeltilen
  kuralı yeniden açın (*Açık*'ı işaretleyin). Bir kural kaydedilirken (form, REST API, bir
  küme düğümünün düzenlemesi) yeni (ya da değişmiş ya da yeniden açılmış) her düzenli ifade
  önce kendi işçisinde 1024 karaktere kadar (bir aramanın en fazla okuduğu; desenin kendi
  karakterlerinden diziler de) deneme metinleri üzerinde çalıştırılır: orada bir araması iki
  kez bir saniyeden uzun süren ifade **reddedilir** (sınırın on katı: hemen kapatılırdı);
  işçinin denemesini bitiremediği (iki kez bekletildiği) ifade de, derlenmeyen ya da boş
  metinle eşleşen ifade de (her satırla eşleşirdi). Orada 100 ms'den ya da 25 ms'den uzun
  süren için uyarılır (deneme metni gibi bir trafik onu kapatır ya da daha yavaş veya daha
  yoğun bir makinede kapatabilir). Bu süreler bu makinenindir: aynı desen bir Raspberry
  Pi'de bir PC'dekinin birkaç katı sürer. Bir düzenlemenin denemesi en fazla 5 saniye sürer
  ve düzenleme yapılandırmanın kilidini almadan önce çalışır, yani başka hiçbir değişiklik
  onu beklemez; bu sürede sıra gelmeyen bir düzenli ifade reddedilir (bir kerede daha az
  yeni ifade kaydedin). Saklı bir kural yeniden denenmez, yani başka bir şeyin
  düzenlenmesini bekletmez; bir içe aktarma ya da geri yüklenen bir yedek de denenmez (yavaş
  bir kuralı çalışırken alınan ihlaller kapatır). Uzun sürdüğü bilinen
  biçimler için **uyarılır** ama kabul edilir (kaydın
  bildirimi, REST yanıtının `warnings` alanı): içinde tekrar olan tekrarlı bir grup
  (`(a+)+`, `(\w+\s)*`: `[\w\s]+` yazın), bir tekrarın içinde aynı biçimde başlayabilen
  seçenekler (`(a|a)*`), aynı karakterleri alabilen ve ardından başka bir şey gelen iki
  tekrar (`.*a.*b`, `\w+\d+x`: bir kural satırın her yerinde eşleşir, baştaki `.*`
  gerekmez), bir geri başvuru (`\1`).
- **Ne sıklıkla:** bir kural aralığı başına en fazla bir kez bildirir; aradaki eşleşmeler
  sayılır ve sonraki bildirim kaç tane olduğunu söyler (`more_matches`). İçerik
  bildirimlerinin kendi kuyruğu ve kendi sınırı vardır, düğüm için dakikada 10, adilce
  paylaşılır: son 10 dakikada bildirim göndermiş kurallar 10'un 6'sını paylaşır, her biri en
  fazla kendi payını (ve dakikada 3), göndermemiş bir kural (seyrek bir uyarı, bir `PANIC`
  kuralı gibi) 10'un hepsini kullanabilir. Sınırın beklettiği bir bildirim bekler; eşleşmesi
  hemen eşlemenin log'una yazılır. Bekleyenler saniyenin onda biri kadar arayla yeniden
  denenir, son bildirimi en eski olan kural önce, ve yer açılır açılmaz gider, aradaki
  eşleşmeler içinde sayılır: seyrek bir uyarı en fazla dakikanın ilk bildirimleri eskiyene
  kadar bekler (aynı anda sınırdan fazla seyrek uyarı gelirse daha uzun) ve geveze kurallar
  düzenli bir kuralı aç bırakmaz. Kuyruğa alınamayan bir bildirim de böyle bekler. Diğer
  olaylar kendi
  sınırlarını korur, dakikada 20, ve *İçerik kuralı kapatıldı* onlarla gider: kaç kural
  eşleşirse eşleşsin, kaybolan bir cihaz, kopan bir bağlantı ya da kapatılan bir kural onlar
  yüzünden ne bekler ne atlanır.
- **Ne gönderilir:** başlık *ser2netweb `<düğüm>`: `<eşleme>` — trafik içeriği eşleşti*; metin
  kuralı, türünü, yönü, zamanı (milisaniyesiyle) ve alıntıyı verir — eşleşmenin çevresindeki
  satır (en fazla 200 karakter, kesildiği yerde `…`; kontrol karakterleri `\x1b` gibi) ya da
  hex için köşeli
  parantez içinde eşleşen baytlar ve her iki yanında 16 bayta kadar. Genel JSON webhook şu
  alanları da alır:

  ```json
  {"event": "content_match", "mapping": "PLC-1", "node": "hat-3", "detail": "...",
   "mapping_id": "a1b2c3d4e5f6", "rule": "Aşırı ısınma", "rule_index": 0, "match": "regex",
   "pattern": "TEMP=(\\d+) ALARM", "direction": "from_device",
   "matched_at": "2026-12-12T19:52:07.123+03:00", "excerpt": "TEMP=98 ALARM",
   "excerpt_format": "text", "more_matches": 3}
  ```

  Alıntı bir cihazın ya da istemcinin gönderdiğidir, bu yüzden sohbet servisleri onu düz
  metin olarak alır: Slack `&`, `<` ve `>` kaçışlı, Discord her Markdown işareti kaçışlı ve
  bahsetmeler kapalı, Microsoft Teams Markdown'sız bir kart öğesinde; bir alıntı kimseyi
  çağıramaz, başka bir metnin altında bağlantı gösteremez, kendini biçimlendiremez. Telegram
  ve e-posta zaten düz metin alır.
- **Gizlilik:** alıntı trafiğin kendisidir: Ayarlar → *Bildirimler* → *Kişisel verileri
  gönderme* açık değilse bildirim servislerine olduğu gibi gider; açıksa `content_match`
  alıntı taşımaz (yalnızca kural, yön, zaman ve eşleme; eşlemenin log'u alıntıyı tutar).
  Parola ya da başka gizli bilgilerin yazıldığı yerle eşleşen bir kural yapmayın (bir
  konsola `Password:`'ten sonra gönderilenler gibi).
- **Canlı ve varsayılan:** kurallar eşleme ayarlarıdır, diğerleri gibi varsayılan olarak
  kaydedilene kadar canlıdır ([Canlı ve varsayılan ayarlar](#canlı-ve-varsayılan-ayarlar));
  çalışan kurallar canlı olanlardır ve her saniye yeniden okunur. `config.json`'da saklanan
  ve kullanılamayan bir kural (elle yazılmış) kullanılmaz, eşlemenin log'u nedenini söyler;
  form ve REST API onu nedeniyle reddeder. 3.6.0'dan önceki bir sürüm `config.json`'u
  kaydederken kuralları atar; kuralı olmayan bir eşleme eskisi gibi yazılır.

## Önyükleyici ortamı

> **Önizleme (3.6.0).** Çalışır ve sınanmıştır, yine de değişebilir. **Sınananlar:**
> Debian'ın U-Boot 2019.07, 2021.01, 2023.01, 2024.01 ve 2025.01 sürümleri QEMU'da (CI'da:
> okuma, üç yazma yöntemi, saveenv'in başarısı ve başarısızlığı, durdurmalar, bozuk bir
> kayıtlı kopya) ve bir U-Boot benzetimi (hush ve basit ayrıştırıcı, ortam ve sürüm başına
> saveenv yanıtları, Linux ve `fw_setenv`, özel profiller, meşgul kartlar, yer değiştirmiş
> adaptörler). **Henüz sınanmayanlar:** gerçek kartlar ve üretici U-Boot'ları (başka
> ortamlar, başka istemler ve yanıtlar). **Otomatik sıfırlama kapalıdır:** bir yönetici
> ayarlayana kadar (eşleme → **Düzenle** → **Önyükleyici**) eşlemenin sıfırlaması *yok*tur.
> Gördüklerinizi bildirin — işin dökümü
> (kartın önyükleyici bölmesinde *İşler*; gizli değerler `******` görünür), kart ve U-Boot
> sürümü —
> bir [issue](https://github.com/haliskilic/ser2netweb/issues) olarak. `GET /api/v1/info`'da
> `bootloader-env` özelliği `preview` altında da listelenir.

![Bir eşleme konsolunun önyükleyici bölmesi (Önizleme): kartın anlık görüntüleri, ikisi karşılaştırılmış](../screenshots/tr/12-bootloader.png)

Bir kartın **U-Boot ortamı** (özel bir profille başka bir önyükleyicinin ya da bir cihaz
CLI'ının ayarları da) seri konsolu üzerinden okunur, karşılaştırılır ve yazılır; tarayıcıdan
ya da REST API'den. [Konsol dizilerinin](#konsol-komutları-ve-diziler) üzerine kuruludur: her
işlem, çalışırken portu tek başına tutan, denetim kaydına geçen ve dökümü saklanan bir iştir.

**Nerede:** önyükleyicisini bir yöneticinin ayarladığı bir eşlemenin (3.8.0: eşleme →
**Düzenle** → **Önyükleyici**, aşağıda; *yok* olarak ayarlanmış bir eşleme hiçbir yerde
bundan bir şey göstermez) eşleme tablosunda, operatörler ve yöneticiler için adının altında
bir satırı vardır — türü (**U-Boot** ya da **diğer**) ve durumu: *varsayılanla aynı* ya da
*varsayılandan farklı* (en yeni anlık görüntüsünün varsayılan ortamıyla karşılaştırması,
*Varsayılanla karşılaştır*'ın söylediği gibi), *henüz okunmadı* (anlık görüntü yok),
*varsayılan yok*, *sorun* (varsayılan ortamı kullanılamıyor: profili yok, okunamıyor ya da
diğer önyükleyici türü için) ve bir iş kartın RAM'deki
ortamını değiştirip kaydetmeden bıraktığı sürece *kalıcı değil* — ve konsolunu önyükleyici
bölmesiyle açan bir **Önyükleyici** düğmesi. İzleyiciler bunların hiçbirini görmez.
Konsoldaki **Önyükleyici…** düğmesi aynı bölmeyi açar: **Karttan oku**, **Varsayılanla
karşılaştır**, **Varsayılan ortama dön**, **Profil uygula…**, **Tek değişken…**, **Birkaç
kart…**, **Anlık görüntüler** ve **İşler**. Cihaza yazamayan bir konsolda — salt okunur bir
eşleme, bir Modbus gateway, bir seri↔seri köprü — iş çalışmaz ve bölme kayıtlı olanı
gösterir: **Varsayılanla karşılaştır**, **Anlık görüntüler** ve **İşler**.

- **Anlık görüntüler** bu karttan okunanları — okumaları, bir yazmanın sakladığı yedekleri
  ve yazmadan sonraki ortamı — en yenisi önde listeler: birini **görüntüle** ya da birini bu
  kartın başka bir anlık görüntüsüyle, **başka bir kartın** son ya da seçilen anlık
  görüntüsüyle (kartı, sonra *son anlık görüntüsü*nü ya da kendi görüntülerinden birini
  seç) veya eşlemenin **varsayılan ortamıyla** (varsa; *Varsayılanla karşılaştır*'ın son
  görüntü için yaptığı gibi: birleştir kipinde yalnızca varsayılanın değişkenleri,
  korunan değişkenler hiçbir zaman) **karşılaştır**. Yöneticiler birini **profil olarak
  kaydeder** ya da siler.
- **İşler** bu kartın işlerini (ya da *Göster: tüm kartlar* ile her kartın işlerini;
  saklandıkları sürece silinmiş bir eşlemeninkileri de) listeler: durumları, **Ayrıntılar**
  (çalıştığındaki gibi sonucu), **Döküm** ve çalışan bir iş için **Durdur**.

**Ayarlar → Önyükleyici profilleri** (operatörler okur, yöneticiler düzenler; izleyiciler
görmez) **profilleri** — görüntüle, ekle, düzenle, sil ve her birinde onu birçok eşlemeye
birden uygulamak için **Birkaç kart…** — ve hâlâ bekleyen güç açma istekleriyle güç açma
deposunun alarmını gösteren **sıfırlama kuyruğunu** tutar. 3.7'ye kadar bunlar, anlık
görüntüler ve işlerle birlikte üst çubuktaki bir **Önyükleyici** sayfasındaydı; adresi,
`/bootenv`, artık Ayarlar → Önyükleyici profilleri'ne götürür.

![Ayarlar → Önyükleyici profilleri: profiller ve sıfırlama kuyruğu](../screenshots/tr/12-bootloader-profiles.png)

**Bir eşlemenin önyükleyicisi** (3.8.0; eşleme → **Düzenle** → **Önyükleyici**, yalnızca
yöneticiler — operatörler formun bu bölümünü görmez; ayarları gizli alanlar olmadan REST
API'den okuyabilirler). **Önyükleyici**: *yok* (varsayılan:
eşlemede hiçbir iş çalışmaz ve onun için önyükleyiciden hiçbir şey gösterilmez),
**U-Boot** ya da **diğer** (başka bir önyükleyici ya da bir cihazın kendi komutlarıyla
sürülen komut satırı). U-Boot ve diğer için şunları gösterir:

- **Varsayılan ortam:** kartın türünde bir profil (ya da *yok*; okunamayan bir profil
  sorunuyla listelenir, seçilemez), ona dönüşün kullandığı kip (birleştir ya da tam), yöntem
  A için RAM adresi, profilin parametrelerinin bu karttaki değerleri (boş olan saklanmaz: bir
  iş parametrenin o andaki profilde yazan varsayılanını alır; varsayılanı olmayan bir
  parametreye bir değer gerekir) ve kartın bildirmesi gereken kimlik (beklenen `serial#` ve
  `ethaddr`). Başka bir önyükleyici türü, diğer türün profilindeki bir varsayılan ortamı form
  kaydedilince kaldırır (DELETE); yeni türde bir profil seçilirse kalmaz.
- **Bağlantı:** önyükleyicinin komut istemi (boşsa karttan öğrenilir), bir komutun yanıtının
  ne kadar sürebileceği, otomatik açılış metni (bir düzenli ifade; yerleşik olanı U-Boot'un
  bilinen metinlerini tanır) ve otomatik açılışın nasıl durdurulacağı — bir tuş (Space,
  Enter, Ctrl-C) ya da `AUTOBOOT_KEYED`'in **durdurma metni** (gizli bir alan).
- **Sıfırlama:** *yok — hiçbir iş kartı sıfırlamaz* (varsayılan), kendi sıfırlama komutu,
  bir DTR ya da RTS darbesi (süresi ve kutupluluğu) ya da tek istek ya da iki istek (gücü
  kapat, bekle, gücü aç) olarak bir **webhook** — açılıp kapatılabilen bir priz —;
  webhook'ların URL'leri ve ek bir başlık satırı gizli alanlardır; sıfırlamadan sonraki
  bekleme.
- **Hız ve satır sınırları** (kapalı): karakter ve satır başına beklemeler, yansıma (echo)
  denetimi, `setenv` satırları için konsolun satır sınırı (256) ve sözcük sınırı (16).
- **Linux oturumu** (kapalı; yöntem C): kullanıcı, parola (gizli bir alan), kabuk istemi,
  `sudo`, `fw_printenv` / `fw_setenv` komutları ve geçici dosyalar için bir klasör.
- **Diğer önyükleyicinin komutları** (yalnızca *diğer* türünde): bir değişkenin nasıl
  atanacağı, silineceği, kalıcı kaydedileceği ve listeleneceği, listeden tek bir değişkeni
  okuyan düzenli ifade, fabrika ayarları, değerlerin tırnaklanması ve cihazın hata metinleri.

![Bir eşlemenin formu: Önyükleyici bölümü (U-Boot, bir varsayılan ortam, iki adımlı bir webhook sıfırlaması)](../screenshots/tr/12-bootloader-form.png)

**Gizli alanlar** asla gösterilmez: form birinin **belirlendi**ğini söyler, boş bırakılan alan
onu korur, **Kayıtlı değeri sil** onu siler. Bu ayarlar eşleme uygulandığında — **Uygula**
ya da **Uygula ve varsayılan olarak kaydet**, yeni bir eşlemede de — **hemen kaydedilir** ve
**eşlemenin canlı ve varsayılan ayarlarının parçası değildir**
([Canlı ve varsayılan ayarlar](#canlı-ve-varsayılan-ayarlar)): *Varsayılana dön* ve yeniden
başlatma onları korur. Her değişiklikleri [değişiklik geçmişinde](#değişiklik-geçmişi) bir
sürümdür ve eşlemenin altında gösterilir (3.9.0'dan beri); bir adminin eşlemeyi *O hâline
geri yükle*'mesi onları da geri getirir. Yalnızca Önyükleyici bölümü değiştiyse yalnızca o kaydedilir: eşleme
yeniden uygulanmaz, böylece istemcileri ve karttaki bir iş sürer; bir ret alanında gösterilir,
form açık kalır. Bir eşlemenin **Kopyala**'sı onları (gizli alanlar dahil; sunucuda
kalırlar) — sıfırlama webhook'unun URL'leri ve başlık satırı hariç: bir yönetici ona kendi
prizini verene kadar kopyanın webhook sıfırlaması *yok*tur, böylece asıl kartın gücünü asla
açıp kapatmaz — ve varsayılan ortamının profilini, kipini ve RAM adresini alır; öteki kartın
olan değerlerini ve kimliğini almaz. **Ayarlar → Eşlemeleri dışa / içe aktar** (3.9.0) da
onları eşlemeyle birlikte taşır — gizli alanları asla — varsayılan ortamıyla ve adını verdiği
profille birlikte; onları yalnızca bir yöneticinin içe aktarması alır ([Yapılandırma & durum
dosyaları](#yapılandırma--durum-dosyaları) içinde *Önyükleyiciler eşlemeleriyle birlikte
taşınır*). Eşleme kaydedildiği hâlde önyükleyici ayarları
reddedilirse bir bildirim bunu söyler ve form, yazılanlarla ve nedeni kendi alanında olarak
yeniden açılır; form, onlar kaydedilene kadar kaydedilmemiş sayılır. Bu ayarlar başka yerde
(başka bir yönetici, bir sekme, REST API) değiştirilmeden önce açılmış bir form reddedilir ve
bunu söyler; yeniden kaydetmek o değişikliğin yerine yazar. Bu sürümün okuyamadığı ayarlar
(elle yapılmış bir düzenleme, başka bir sürümün bir alanı) okunabilenlerle açılır: kaydetmek
onların yerine yazar. Bir eşlemeyi *yok* yapmak diğer
ayarlarını (ve varsayılan ortamını) yeniden açıldığı zaman için korur. İşler yalnızca salt
okunur olmayan ve Modbus gateway olmayan bir ağ eşlemesinde, o çalışırken çalışır; diğerlerinde
bölme yalnızca kayıtlı verileri gösterir. REST API çağrıları `GET` / `PUT
/api/v1/mappings/<id>/bootloader`'dır (bkz. REST bölümü).

**Profiller**, `{ipaddr}` ya da `{serial}` gibi parametreler içerebilen (türleri ve
denetimleri dizilerdeki gibi) adlandırılmış değişken listeleridir (`ad=değer`; `ad=`
değişkeni siler). `${loadaddr}` U-Boot'un kendi değişken başvurusudur ve olduğu gibi kalır;
`{{ad}}`, `{ad}` metninin kendisidir. Bir profil elle yazılır, bir metinden içe aktarılır
(`fw_printenv` çıktısı olduğu gibi; U-Boot'un `printenv`'i — son satırından,
"Environment size"dan tanınır — ve `env export -t` ters eğik çizgiyi `\\` olarak kaçışlar:
ikincisi export biçimini ister) ya da bir anlık görüntüden veya
bir metinden kaydedilir — o zaman değerleri tam olarak yazdıklarını anlatır (süslü
parantezleri `{{…}}` olarak yazılır); olduğu gibi uygulanan bir metnin ya da dosyanın
parametresi yoktur. Seçenekleri nasıl yazılacağını
söyler: yöntem, yöntem A için RAM adresi (varsayılan
`${loadaddr}`; yoksa `${kernel_addr_r}`, `${scriptaddr}`), korunan değişkenler, saveenv ve
sıfırlamadan sonraki denetim. **Karta nasıl ulaşılacağı eşlemenindir** (3.8.0, eşleme →
**Düzenle** → **Önyükleyici**, yukarıda; 3.7'ye kadar profilindi): komut
istemi (boşsa öğrenilir), karakter ve satır başına duraklamalar, yansıma (echo) denetimi,
`setenv` satırları için konsolun satır sınırı (256) ve sözcük sınırı (16), sıfırlama
(**yok — varsayılan: hiçbir iş kartı sıfırlamaz**; ya da bir yöneticinin ayarladığı kartın
sıfırlama komutu, kutupluluğu ve süresiyle bir **DTR ya da RTS darbesi**, ya da bir
**webhook** — açılıp kapatılabilen bir priz; *Önce kartı sıfırla*, `reset: true` ve
sıfırlamadan sonraki denetim bunlardan birini ister), otomatik açılış metni ve nasıl durdurulacağı
(bir tuş ya da `AUTOBOOT_KEYED`'in durdurma metni) ve Linux çalıştıran bir kart için oturum
açma ile `fw_printenv` / `fw_setenv` komutları. Her iş, hangi profili uygularsa uygulasın
bunları kullanır. 3.7'den kalan bir profil kendi ayarlarını `config.json`'da hâlâ taşır,
kullanılmaz (düzenleyicisi bunu söyler; eski sürüme dönüş için saklanırlar). **Gizli
alanlar** — otomatik açılışı durduran
metin, Linux parolası, webhook'ların URL'leri ve başlık satırı — diğer parolalar gibi
`config.json`'da (`bootenv.boards.<eşleme kimliği>.credentials`) saklanır, hiç gösterilmez (sayfalarda,
REST API'de ve değişiklik geçmişinde REDACTED; boş bırakılan alan kayıtlı olanı korur).
Webhook'un gövdesi gizli bir alan değildir ve operatörler onu görür: bir prizin API anahtarını
başlık satırına ya da URL'ye koyun. Webhook'un URL'sindeki (yalnızca yolunda ve sorgusunda:
asla şemasında ya da ana bilgisayarında) ve gövdesindeki parametreler **eşlemenin varsayılan
ortamının değerleridir** — bir yöneticinin; asla bir operatörün değil, o hangi prizin
açılıp kapanacağını seçerdi —; URL'de URL kodlu, bir JSON gövdede JSON metni olarak
(parametreleri metinlerinin içinde olmalı), başka bir gövdede URL kodlu yazılır. İşin
dökümü durdurma metnini ve parolayı `******` olarak gösterir; trafik geçmişi baytları
gönderildiği gibi kaydeder.

**Tek ya da iki adımlı webhook sıfırlamaları, PDU başına bir kuyruktan.** Bir webhook
sıfırlaması (`options.reset.method` `"webhook"`) ya **tek bir istektir** (`webhook_mode`
`"single"`, varsayılan: bir PDU'nun güç döngüsü çağrısı — *Sıfırlama webhook URL'si*,
`webhook_method`, `webhook_body`) ya da **iki istek** (`"two_step"`: bir güç kapatma isteği
— *Güç kapatma webhook URL'si*, `off_method`, `off_body` —, ardından `off_s` saniye güçsüz
(0–300, varsayılan 5), ardından bir güç açma isteği — *Güç açma webhook URL'si*,
`on_method`, `on_body`); iki adım da başlık satırını ve yukarıdaki parametre
kurallarını kullanır; URL'leri olmayan bir webhook sıfırlaması eşlemenin önyükleyici
ayarları kaydedilirken reddedilir. `off_s`, PDU'nun kendi eklediği her gecikmeden ("gecikmeli kapatma" ya da
sıralama ayarı) uzun olmalıdır, yoksa güç açma isteği önce gelebilir.

Her istek hedefinin (şema, ana bilgisayar ve port, yazıldığı gibi: adıyla ve adresiyle ya da
http ve https üzerinden aynı PDU iki hedeftir) **sıfırlama kuyruğundan** geçer: PDU başına
aynı anda bir istek ve önceki istekten (başlangıcından ve bitişinden) en az bir saniye
sonra, gelen önce; böylece aynı anda sıfırlanan on kart bir PDU'ya on isteği birlikte
göndermez; farklı PDU'lara giden istekler yan yana gider. Bir yönetici ikisini de
Ayarlar → Önyükleyici profilleri'nde ayarlar (*Sıfırlama kuyruğu*,
`PUT /api/v1/bootenv/settings`, `config.json`'ın `bootenv.reset_queue` alanında saklanır;
canlı bir ayar değildir; bir değişiklik bekleyen isteklere de ulaşır), bir isteğin ne kadar bekleyebileceğini de
(varsayılan 300 sn): daha uzun bekleyen istek sıfırlama adımını başarısız kılar ("…
sıfırlama kuyruğunda … bekledi ve gönderilmedi"). İşin ilerlemesi kuyruktaki yerini
gösterir. İki adımlı bir sıfırlama güç kapatma ve güç açma isteklerini ayrı ayrı kuyruğa
koyar — kartın beklemesi kuyruğun dışındadır, böylece arada başka kartların istekleri
gider. Sıfırlamaları aynı prizi açıp kapatan (çözülmüş URL'leri aynı: iki konsollu tek bir
kart) iki eşleme birbirine karışmaz: önyükleyici ayarları onu webhook ile sıfırlayan bir
eşlemedeki iş o prizi **tüm çalışması boyunca** tutar; böylece öteki
eşlemedeki iş o bitene kadar bekler ("aynı prizi açıp kapatan bir eşlemedeki başka bir iş
çalışıyor") ve ilki yazarken ya da kaydederken gücü kesemez. (Sıfırlaması webhook olmayan
bir eşleme hiçbir şey tutmaz: iki konsolun eşlemesine de aynı webhook sıfırlamasını verin.)

**Bir kart asla güçsüz bırakılmaz.** Güç kapatma isteği gitmeden önce veri klasörüne bir
kayıt yazılır (`bootenv/power-on.json`, atomik olarak, olay döngüsünün dışında, yalnızca
ser2netweb'in hesabının okuyabildiği bir klasörde — Windows'ta da; aynı anda birçok sıfırlama
birbirinin kaydını kaybettirmez ve bir okuyucu asla bir disk yazımını beklemez).
Eşlemeyi, işin uyguladığı profili ve parametre değerlerini, ayrıca güç açma isteğini
çözüldüğü gibi **sabitlenmiş** olarak tutar — yöntem, URL, gövde ve başlık satırı
(`config.json`'daki gizli bilgilerle aynı güven) —; böylece gücü kapatılan priz açılır. Her
deneme onu eşlemenin önyükleyici ayarlarının şimdi çözüldüğü istekle karşılaştırır:
yalnızca başlık satırının değeri
farklıysa (yenilenmiş bir token) yenisi kendiliğinden kullanılır; başka her fark — başka bir
URL, gövde ya da yöntem, başka bir başlık adı ya da isteği başka yere yönlendirebilecek bir
başlık (`Host`, `Forwarded`, `X-Forwarded-*`), silinmiş, önyükleyicisi kaldırılmış ya da
artık iki adımda sıfırlanmayan bir eşleme — sabitlenmiş isteği tutar ve bunu bölmede ve
Ayarlar → Önyükleyici profilleri'nde söyler (PDU'nun adresi yalnızca
yöneticilere; karşılaştırma bir sayfa her açıldığında yeniden yapılır, böylece son denemeden
beri düzenlenmiş ayarlar hemen görülür); bir yönetici açıkça **önyükleyici ayarlarının
şimdiki isteğini kullanabilir**: pencere iki isteği gösterir — yöntem, PDU (şema, ana makine
ve port), URL'nin parmak izi (`#…`, aynı URL için aynı; ayarlarda olduğu gibi bir webhook
URL'sinin yolu ve sorgusu asla gösterilmez: anahtarlar oralarda da durur, Home Assistant'ın
`/api/webhook/<id>`'si gibi) ve gövde —, yönetici onaylar ve kayıt ya da ayarlar sayfa onları
gösterdiğinden beri değiştiyse sunucu reddeder (409, "yeniden bakın", kaydın şimdiki
hâliyle; böylece yeniden onaylamak başarılı olabilir) (`{"use_current": true, "token": …,
"expect": …}` ile — bir yöneticinin `GET`'inin verdiği gibi; istekler ve özet yalnızca bir
yeniden hedefleme önerilirken vardır — `POST /api/v1/mappings/<id>/bootenv/power-on`; iki
hedefle denetim kaydına geçer). Eski isteğin o sırada süren bir denemesi yeniden hedeflenen
kaydı asla silmez: yeni istek ardından gönderilir ve yöneticinin aldığı yanıt onun yanıtıdır.

Güç açma isteği, kartın kendi güç kapatma isteği *bittikten* sonra gider — aynı anda iki
isteğe izin verilse de —, ne olursa olsun: kapatma başarısız oldu (bir ret, 4xx, kartın büyük
olasılıkla kapatılmadığı anlamına gelir — bu söylenir —, ama açma yine de gider), iş
beklerken durduruldu ya da başarısız oldu (o zaman hemen, kuyruğun aralığından sonra) ya da
ser2netweb duruyor. Güç açma istekleri kuyrukta diğerlerinin **önüne** geçer ve orada
**asla zaman aşımına uğramaz**. Sıfırlamanın işi beklemesindeyken kayıt **onun işinindir**:
bölme ve Ayarlar → Önyükleyici profilleri "iki adımlı bir sıfırlama sürüyor" der ve bir
yönetici onu ne yeniden
gönderebilir ne iptal edebilir (işi durdurmak da onu gönderir). Başarısız olan bir deneme —
2xx dışında her yanıt, hiç yanıt olmaması ya da HTTP olmayan her şey (SSH'a ulaşan yanlış
yazılmış bir port, bir TLS hatası) — **arka planda yeniden denenir**: 5 sn sonra, sonra 10,
20 … 5 dakikada bire kadar, sonsuza dek, yanıtlanana ya da bir yönetici iptal edene kadar;
yeniden deneme döngüsü izlenir ve bir hatayla biterse yeniden başlatılır. Her başarısızlık
günlüğe yazılır, eşlemenin önyükleyici bölmesinde ve Ayarlar → Önyükleyici profilleri'nde
gösterilir ve
*Kartın gücü kapalı olabilir* (`board_power_off`: PDU başına bir tane, kartlarını adlarıyla
verir; varsayılan olarak açık, *Seri cihaz kayboldu* işaretli olan yerlere de gönderilir)
bildirimi olarak gönderilir; orada bir yönetici onu hemen **yeniden gönderebilir** ya da kartın
gücünü denetledikten sonra **iptal edebilir** (`POST` / `DELETE
/api/v1/mappings/<id>/bootenv/power-on`, iptal gösterilen `token`'ı ister; ikisi de
yöneticinin adı ve sonucuyla denetim kaydına geçer). O zamana kadar o eşlemedeki (ya da onun
prizindeki) bir sonraki iş onu önce gönderir ve yanıtlanana kadar başka bir şey yapmaz — bir
durdurma işin beklemesini bitirir, isteği değil — ve güç geri geldiyse iş kartın açılışını
bir sıfırlamadan sonraki gibi yakalar; işin reddi nedenini, kaydın kimin olduğunu (belki aynı
prizdeki başka bir eşlemenin) ve nasıl temizleneceğini söyler. Bir arka plan denemesi, çalışan
bir işin tuttuğu bir prizi en fazla bir dakika bekler (sonra başarısız bir denemedir, yeniden
denenir).
Silinmiş bir eşlemenin kaydı bir yönetici iptal edene kadar kalır (Ayarlar → Önyükleyici
profilleri'nde listelenir, yeniden denenir).

Bir **sunucu durdurmasında** güç açma istekleri önce gider: `off_s` beklemesindeki bir
sıfırlama onu hemen bitirir ve güç açma isteğini gönderir (güçsüz kalınan sürenin kısalması,
güçsüz bırakılan bir karttan iyidir), saklananlar gönderilir ve yeni bir güç kapatma gitmez
(bir kartı kapatmak üzere olan bir sıfırlama temiz biçimde başarısız olur: "ser2netweb
duruyor"). Durdurmanın geri kalanıyla yan yana sürerler — saveenv yanıtını bekleyen işler
önce onu alır (en fazla 30 sn; o zamana kadar yanıt vermeyen bir saveenv işiyle birlikte
kesilir ve kartı işaretli kalır), sonra işler, eşlemeler ve portlar durur — ve o zamana kadar
yanıtlanmayanlar en sonda son bir bekleme alır: PDU başına her biri için yaklaşık 3 sn ve
yöneticinin aralığı, artı 10 sn, en fazla 110 sn. Buna sığıyorlarsa yöneticinin aralığını,
sığmıyorlarsa daha kısasını (en az 0,5 sn) kullanırlar. İki bekleme de durdurmanın geri
kalanının 20 sn'sinin üstüne eklenir (ondan önce 5 sn HTTP durdurması), böylece hiçbiri onu
kısaltmaz; bu, birkaç düzine kart için yeterli süredir. Gelen systemd unit'leri
`TimeoutStopSec=180`, `docker-compose.yml` ise `stop_grace_period: 180s` (`docker run
--stop-timeout 180`) ayarlar ve iki beklemeyi de, trafik geçmişinin kendi 4 sn'siyle birlikte
11 sn payla (en fazla 169 sn) karşılar; snap, Alpine ve Gentoo tariflerinin OpenRC betikleri
(`retry="TERM/180/KILL/5"`) ve Homebrew servisi (`stop_timeout 180`) da öyle; Windows,
durdurma ilerlediğini bildirdikçe bekler. Durdurmayı daha erken öldüren bir servis yöneticisi
(systemd'nin varsayılan 90 sn'si, Docker'ın 10 sn'si, OpenRC'nin 5 sn'si, MacPorts başlangıç
öğesinin 20 sn'si, FreeBSD kapanışında tüm servislere birlikte tanınan 90 sn'lik
`rcshutdown_timeout` — `service ser2netweb stop` kendisi bekler) kalanları diskte bırakır.
Yanıtlanmayan her şey
diskte kalır ve bir sonraki başlangıçta, eşlemesinde herhangi bir iş çalışmadan önce
gönderilir.
**Ayrıştırılamayan** bir `power-on.json` bir **alarmdır**: kenara taşınır
(`power-on.json.bad-<zaman>`, asla üzerine yazılmaz), günlüğe yazılır ve bildirilir;
içinden hâlâ okunabilen kayıtlar bir yöneticinin incelemesi için geri yazılır (her biri kartı
denetledikten sonra gönderilir ya da iptal edilir — yeniden başlatmalarda kalırlar, işlenmiş
olan geri gelmez); bir yönetici kartların gücünü denetleyip onaylayana kadar (Ayarlar →
Önyükleyici profilleri, `DELETE /api/v1/bootenv/power-on/unreadable`; bozuk kopya saklanır,
başlık satırları boşaltılır) bir kartı webhook ile sıfırlayabilecek işler reddedilir — yeniden başlatmadan
sonra da. **Okunamayan** biri (izinleri, bir G/Ç hatası)
asla taşınmaz ve üzerine yazılmaz: alarm bunu söyler ve 30 sn'de bir yeniden okunur. Her
webhook isteği denetim kaydındadır (`bootenv_reset_request`: eşleme, adım, hedef, HTTP durumu
ve kimin adına). Komut ve DTR / RTS sıfırlamaları kuyruğu kullanmaz; webhook istekleri asla
bir HTTP vekil sunucusundan geçmez (başlık satırı ve URL gizlidir).

**Bir uygulama sırasıyla şunları yapar** (her adım işin ilerlemesinde görünür):
1. **Komut istemine ulaşma:** önce dinlenir — yazdırmayı sürdüren bir kart (açılış, flash
   yazımı) rahat bırakılır ve ona hiçbir şey gönderilmez — sonra **Ctrl-U** (birinin konsolda
   yazıp bıraktığı satır silinir, çalıştırılmaz) ve bir **boşluk satırı** (boş bir komut).
   Asla tek başına Enter gönderilmez: U-Boot onu "son komutu yinele" diye okur (`run`, `sf`,
   `nand`, `env`, `tftpboot` … yinelenir) — bir oturum açma isteminde hariç. Ctrl-C yalnızca
   hiçbir şeyin çalışamayacağı yerde gönderilir: bir hush devam isteminde (`> `, birinin
   bıraktığı açık bir tırnak; yarım satır silinir, çalıştırılmaz) ve işin kendi satırı yarıda
   kesildikten sonra (bir geri alma bir şey yazmadan önce). **Yanıt vermeyen bir kart
   sıfırlanmaz:** birinin komutunu çalıştırıyor olabilir (`sf erase`, `mmc write` yalnızca
   Ctrl-C'yi yoklar), bu yüzden iş durur ("kart yanıt vermiyor"); ancak sıfırlaması istenmişse
   (`reset: true`), eşlemenin önyükleyici ayarlarında bir sıfırlama varsa, kimse bağlı değilse ve 60 saniyedir —
   bitmiş bir oturumdan da, eşleme yeniden başlatılmadan önce de — karta kimse bir şey
   göndermemişse sıfırlar ve bunu sıfırlamadan önce söyler. İstemi yanıt veren
   ama yöntem A ya da B seçildiği hâlde Linux çalıştıran bir kart önyükleyici ayarlarının dediği gibi sıfırlanır
   (bir okuma yalnızca istenirse; bir uygulama, kartı başka biri kullanmıyorsa ya da son 60
   saniyede ona bir şey göndermemişse, `reset: false` değilse); sonra otomatik açılış metni
   yakalanır, durdurma tuşu ya da metni gönderilir ve açılış metni okunur: "bad CRC, using
   default environment", kayıtlı ortamın yüklenmediğini söyler — bir yönetici zorlamadıkça
   hiçbir iş onun üzerine kaydetmez (eşleme işaretlenir); bir anlık görüntüyü geri yükleyin.
2. **Yoklama:** `version`, `help` (env import, env default, loady, loadx, crc32, saveenv),
   ayrıştırıcı (hush ya da basit olanı), ortamın boyutu ve sınırı, `bdinfo` (DRAM, relocaddr,
   yığın).
3. **Yedek:** `printenv -a` (adı "." ile başlayan değişkenler de — `.flags`, `.callbacks`;
   -a yoksa bir uyarıyla düz `printenv`), kartın kimliğiyle (serial#, ethaddr, board, sürüm)
   bir **anlık görüntü** olarak saklanır; geri yüklemek, o anlık görüntünün tam kipte
   uygulanmasıdır. Bu gizli değişkenler asla yazılmaz ya da silinmez (tam kip onları bırakır,
   fabrika sıfırlaması siler: yedekte vardırlar).
   U-Boot ortamını kaçışlı yazdırır (ters eğik çizgiyi `\\`, satır sonunu satırın sonunda
   bir ters eğik çizgi olarak) ve "Environment size" ile bitirir: ikisi de böyle okunur; o
   satırı olmayan (yarıda kesilmiş) bir printenv işi hiçbir şey yazılmadan durdurur.
4. **Denetimler**, hiçbir şey yazılmadan önce: uygulamadan sonraki ortam boyutu, kartın
   kimliği (beklenen bir `serial#`), korunan ve bir kez yazılabilen değişkenler, RAM adresinin
   DRAM içinde ve U-Boot'un kendi belleğinin altında olması (yöntem A yalnızca DRAM biliniyorsa
   ya da yöneticinin verdiği sabit bir adresle), bir `setenv` satırının taşıyabileceği değerler
   (tek tırnak, basit ayrıştırıcıda art arda boşluklar, satır uzunluğu), geri yazılması gereken
   her korunan değer (fabrika sıfırlaması `ethaddr` ve `serial#` dahil hepsini siler),
   `baudrate` (değiştirmek konsolu kaybettirir: yalnızca zorlanarak) ve Linux'ta varsayılan
   ortamını gösteren bir `fw_printenv` ("bad CRC": zorlanmadıkça reddedilir). Başarısız bir
   denetim hiçbir şey yazmaz.
5. **Yazma**, kendiliğinden seçilen ya da sabitlenen yöntemle: **A** — metnin RAM adresine
   `loady` ile (YMODEM; yoksa `loadx` = XMODEM) gönderilmesi, `crc32`'nin bizimkiyle
   karşılaştırılması, gerçek boyutla `env import -t`; **B** — her değişken için bir `setenv`
   satırı, ayrıştırıcıya göre kaçışlanmış, hızı ayarlı ve yansıması her zaman denetlenmiş;
   **C** — kart Linux çalıştırıyor ve otomatik açılışı durdurulmuyor: betik konsoldan base64
   kodlu bir here-document ile gider (hiçbir değer baytı kabuğa ulaşmaz), `cksum`'u denetlenir,
   ardından `fw_setenv -s`; geçici dosya silinir ve işin açtığı oturum kapatılır. Kendiliğinden seçimde kartta
   `env import`, loady ve güvenli bir RAM adresi varsa A, yoksa B alınır; Linux'ta bulunan
   bir kart C alır.
6. **Hepsinin geri okunması** ve amaçlananla karşılaştırma — yalnızca profilinkiler değil,
   her değişken: bir fark burada, `saveenv`'den önce durdurur.
7. **`saveenv`**: hush'ta `saveenv && echo s2n-saved-<nonce>` olarak gönderilir ve
   yalnızca nonce geri gelince kaydedilmiş sayılır — saveenv'in kendi dönüş kodu (başarısız
   her kaydetme, hiçbir şey yazdırmayanlar da, başarısızlık döner). Yanıtı da U-Boot'un
   kaynaklarının her ortam ve sürüm için yazdırdığı gibi okunur (2018.03 ve sonrası OK ya da
   `Failed (n)` ile biter; eskileri ortamın kendi satırlarıyla — NOR flash'ın "Protected 1
   sectors"ı, yedekli bir SPI flash'ın "Valid environment: 2"si; "No MMC card found", "**
   Bad device" başarısızlıktır — nonce geri gelse de; bir NAND'ın "Skipping bad block"u
   değildir). Basit ayrıştırıcıda (`&&` yok) yalnızca yanıt karar verir; bilinen bir başarı
   ya da başarısızlık olmayan bir yanıt kayıtlı ortamın **bilinmediği** anlamına gelir (asla
   "kaydedildi" değil) — "Saving Environment to …"dan sonra hiçbir şey gelmemesi de (bir
   EEPROM, NVRAM ya da DataFlash başarısızlıkta da bir şey yazdırmaz). Bir başarısızlık,
   bütün ortamın yeniden okunmasının (yalnızca profilinkiler değil, her değişken amaçlandığı
   gibi mi) ardından bir kez daha denenir — saveenv'in yanıtı U-Boot'un varsayılan ortamına
   düştüğünü söylüyorsa değil (başarısız bir SPI flash yoklaması: o zaman asla kaydetmeyin,
   sıfırlayın), RAM'deki ortam değişmişse de değil. Kalıcı ortamı olmayan bir kart
   "uygulandı, kalıcı değil" gösterir. İstenirse **sıfırlayıp yeniden denetleme** (kayıtlı
   kopya bir sıfırlamadan sonra geri okunur; U-Boot o zaman "bad CRC" derse kayıtlı kopya
   bozuktur). saveenv çalışırken gelen bir durdurma onu kesmez: yanıtı beklenir; satırı
   daha yazılırken gelen bir durdurma satırı siler (Ctrl-U) ve geri alır — saveenv hiç
   çalışmadı, hiçbir şey beklenmez. Bir iş onu beklerken eşleme yeniden başlatılmaz, bir
   sunucu durdurması (işleri durdurmadan önce, en çok 30 saniye; kendi 20 saniyelik sınırı
   bu bekleme kadar uzar) bekler ve bir güncelleme çalışan her önyükleyici işini bekler
   (bağlantı noktasını kapatmak DTR ve RTS'yi düşürür; buna göre kablolanmış bir kartı
   sıfırlar).

**`saveenv`'den önce hiçbir şey kalıcı olmaz ve bir başarısızlık geri alınır:** bir iş
kartın RAM'deki ortamını ilk kez değiştirmeden önce o eşlemedeki kart diskte
**kaydedilmemiş değişiklikleri var** diye işaretlenir (konsolun bölmesinde görünür; işaret
kartın serial# ve ethaddr'ını tutar, böylece başka bir bağlantı noktasına geçmiş bir kart —
başka sırayla geri gelen USB adaptörleri — yine tanınır, işaretli eşlemedeki başka bir kart
da engellenmez); işaret, `saveenv` onları kaydettiğinde ya da iş onları geri aldığında
gider. Okunamayan bir işaret dosyası da işaret sayılır. Bir iş ilk değişikliğinden sonra
başarısız olursa ya da durdurulursa kart sıfırlanır (eşlemenin önyükleyici ayarlarında bir yolu varsa ve iş buna
izinliyse) ya da değişenler yedekten geri konur (bir değişken yalnızca yedek onun olmadığını
kanıtlıyorsa silinir) ve denetlenir. Bu yapılamazsa — ya da ser2netweb arada durur, çöker
ya da elektriği kesilirse — işaret kalır, yeniden başlatmadan sonra da: kart sıfırlanana
kadar orada hiçbir iş `saveenv` çalıştırmaz — o değişiklikleri de kaydederdi —; işaret,
kartı sıfırlayan bir işle (*Önce kartı sıfırla*, `"reset_first": true`), kart Linux
çalışırken bulunduğunda ya da bir yönetici kartı sıfırladıktan sonra kaldırdığında gider.
Bir işareti yalnızca **aynı kart** hakkındaki kanıt kaldırır: serial# ya da ethaddr'ı (ikisi
de olmayan bir kart için eşlemesi). Başka bir kartın sıfırlanması, geri alınması ya da
Linux'ta okunması — işaretli eşlemede ya da başka yerde — onu bırakır.

`saveenv` gönderilmiş ve başarı bildirilmemişse (bir flash hatası, bir zaman aşımı, bir
durdurma, hiçbir şey kanıtlamayan bir yanıt) kayıtlı ortam **bilinmez** ve doğru olduğu
bilinen tek kopya kartın RAM'indedir. İş, o karttaki sonraki her iş ve her ret bunu söyler:
**kartı sıfırlamayın ya da kapatmayın — bir okuma (pull) yapın ya da `saveenv`'i yineleyin**
(yeniden uygulayın: önce geri okuma denetlenir; ya da konsoldan `saveenv`). Kaydedilene
kadar hiçbir iş o kartı sıfırlamaz — ne önce sıfırlama, ne istenen bir sıfırlama, ne bir
geri almanınki — biri kaybı kabul etmedikçe: *Bir sıfırlama, saveenv'in saklayamadan
RAM'de bıraktığını kaybettirebilir*, `"ack_unsaved": true`. Kaydetmek (başarılı olan
herhangi bir işin saveenv'i) işareti kaldırır; bir yönetici de kaldırabilir. Tek ortam
kopyası olan bir kartta `saveenv` *sırasında* elektrik kesilirse U-Boot varsayılan
ortamıyla açılır ("bad CRC"): yedek anlık görüntüyü geri yükleyin; yedekli (redundant)
ortamlar güvenlidir.

Ortamı hiç kaydedilmemiş **yeni bir kart** "bad CRC, using default environment" ile açılır
— bozuk bir kopyayla aynı metin, bu yüzden iş orada durur. Yeni bir kart olduğunu bilen bir
yönetici *Yeni kart*ı işaretler (`"new_board": true`): iş o zaman profili U-Boot'un
varsayılan ortamının üzerine kaydeder (bir uyarı bunu söyler).

**Karta ne ulaşır:** değişken adları harf, rakam ve `_ . : / + @ % , # -` karakterlerinden
oluşur (`setenv`'in bayrak, `env import`'un yorum diye okuyacağı `-` ya da `#` ile başlamaz)
ve her komut satırında tırnak içinde yazılır; tek bir değişken bütün `printenv`'den okunur,
asla bir komutta adlandırılmaz; değerler hiçbir denetim karakteri (Ctrl-C, Esc, satır sonu)
içermez; ters eğik çizgi ya da tek tırnak içeren bir değeri yalnızca yöntem A (env import)
yazar — U-Boot'un ayrıştırıcıları ters eğik çizgiyi tek tırnak içinde de okur —; başka bir
önyükleyicinin tırnaklaması (komutları eşlemenin önyükleyici ayarlarında), o komutların
sürdüğü komut satırı içindir — `single` (tek tırnak ya
da ters eğik çizgi yok), `double` (`\ " $` ve ters tırnak kaçışlanır, `!` yok),
`backslash`, `none` (yalnızca düz değerler) — ve değerleri asla `-` ile başlamaz (şablonun
komutuna bir seçenek olurdu), bir `none` değerinin hiçbir sözcüğü de `-` ile başlamaz;
sıfırlama komutu parametresiz sabit bir komuttur; bir
sıfırlama webhook'unun yönlendirmesi izlenmez.

**Kipler:** **birleştir** (yalnızca listelenen değişkenler değişir), **tam** (diğerleri
silinir; korunanlar ve U-Boot'un çalışırken ayarladıkları — `ver`, `stdout`, `filesize`,
`baudrate` … — hariç), **fabrika** (`env default -a`, ardından üzerine profil). **Korunan
değişkenler** — `ethaddr`, `eth*addr`, `serial#` ve profilin kendi listesindekiler — fabrika
dahil her kipte önce okunur ve sonra geri yazılır; kartta zaten olan birine profilin verdiği
değer yazılmaz (bir uyarı bunu söyler), bir yönetici işi **zorlamadıkça**; zorlama fabrika
sıfırlamasını da `env default -f -a` yapar. Değişkeni olmayan bir kart onu alır (yeni bir
kartın `{mac}` ile MAC adresi gibi).

**Bir eşlemenin varsayılan ortamı:** bir yönetici bir eşlemeye önyükleyicisinin türünde bir
profil, o kartın parametre değerlerini, ona hangi kiple dönüleceğini (birleştir ya da tam),
RAM adresini ve beklenen `serial#` ile `ethaddr`'ı atar (eşleme → **Düzenle** →
**Önyükleyici**). **Varsayılan ortama dön** onu uygular; operatörler bunu yöneticinin seçtiği
kiple çalıştırabilir. *Varsayılanla karşılaştır*, kartın son anlık görüntüsünün ondan farkını
gösterir; eşleme tablosu da sonucu satırın durumu olarak gösterir.

**Birkaç kart:** tek bir profil (ya da her kartın varsayılan ortamı) birçok eşlemede birden;
kart başına değerler bir tablodan ya da satırları **eşlemeye** (kimlik ya da ad) veya kartın
**serial#**'ına göre anahtarlanan bir CSV'den — bu durumda her kart bildirdiği serial#'ın
satırını alır, satırı olmayan kart yazmadan önce durur; kartların hiçbiri yazmadan önce
hepsi serial#'larını okur (en çok 10 dakika; işi başlamadan biten bir kart beklenmez) ve
aynı serial#'ı bildiren iki kartın ikisi de durur (kopyalanmış ortamlar).

**Kim ne yapabilir:**

| | izleyici | operatör | yönetici |
|---|---|---|---|
| Profilleri (gizli alanlar olmadan) ve anlık görüntüleri görmek | – | evet | evet |
| Bir kartı okumak, karşılaştırmak | – | evet | evet |
| Kayıtlı bir profili birleştir kipinde, tek değişkeni, varsayılan ortamı uygulamak | – | evet | evet |
| Tam ya da fabrika kipi, zorlama, RAM adresi, kayıtlı profil olmayan bir ortam | – | – | evet |
| Profiller, varsayılan ortamlar, anlık görüntü silmek | – | – | evet |
| Bir eşlemenin önyükleyici ayarlarını okumak (gizli alanlar olmadan; REST API) | – | evet | evet |
| Bir eşlemenin önyükleyici ayarları (tür, sıfırlama, otomatik açılış, oturum, gizli alanlar) | – | – | evet |

**Önyükleyici: uygula** kapsamlı bir REST API token'ı (Ayarlar → API token'ları, bir
yönetici oluşturur) yalnızca bu çağrılara ulaşır ve orada her kipte bir yöneticinin yaptığı
gibi uygular — hazırlık (provisioning) betikleri için; profilleri, varsayılanları ya da bir
eşlemenin önyükleyici ayarlarını düzenlemez. Bir operatörün `expect`'i yöneticinin varsayılan
ortama verdiği kimliğe eklenir, onun yerine geçmez. Her iş, kim çalıştırırsa çalıştırsın ve
hangi profili uygularsa uygulasın, eşlemenin kendi önyükleyici ayarlarını (sıfırlama,
webhook, oturum açma) kullanır.

**Saklanan:** profiller, varsayılan ortamlar ve (3.8.0) eşlemelerin önyükleyici ayarları
(`boards`) `config.json`'ın `bootenv` bölümünde (hemen
yazılır, canlı bir ayar değildir; 3.6.0'dan eski bir sürüm onu ilk kaydında düşürür), anlık
görüntüler veri klasörünün `bootenv/<eşleme>/` klasöründe (eşleme başına son 100), işler
konsolunkilerle birlikte (`jobs/`). Denetim kayıtları: her iş için `bootenv_job` /
`bootenv_job_end`, `bootenv_profile_add` / `_update` / `_delete`, `bootenv_default_set` /
`_clear`, `bootenv_board_set`, `bootenv_board_migrated`, `bootenv_snapshot_delete`,
`bootenv_bulk` (REST API'den `api_` ile).

**3.8.0'a yükseltmek:** 3.8.0'ın ilk açılışı (eski bir sürümün yazdığı bir `config.json`'da)
her eşlemeye önyükleyici ayarlarını bir kez verir ve kaydeder (her kayıtta olduğu gibi bir
yedekle): varsayılan ortamı olan bir eşleme o profilin bağlantı ayarlarını — sıfırlamasını,
otomatik açılışını, komut istemini, hızını, Linux oturumunu ve gizli alanlarını — ve türünü
alır; olmayan ama önyükleyicisi daha önce kullanılmış olan (veri klasöründe anlık
görüntüler, bir işaret, bir güç açma isteği ya da bir önyükleyici işi) bir eşleme, okumalarının
kullandığı gibi yerleşik ayarlarla U-Boot alır; diğer her eşleme *yok* alır ve önyükleyiciden
hiçbir şey göstermez. Açılış günlüğü ayar alan her eşlemeyi (ve hangi profilden aldığını)
yazar, denetim kaydında sayılarla tek bir `bootenv_board_migrated` kaydı vardır. Onları
eşleme → **Düzenle** → **Önyükleyici**'den denetleyin: birkaç eşlemenin paylaştığı bir profil
her birine bir kopya verdi. Profiller eski bağlantı ayarlarını `config.json`'da kullanılmadan
tutar. **3.7.2'ye dönmek** çalışmaya devam eder, ama 3.8.0'da ayarlananları kaybeder: 3.7.2
eskisi gibi profillerin bağlantı ayarlarıyla çalışır (bir eşlemenin 3.8.0'da değiştirilen
önyükleyici ayarları orada yoktur) ve eşlemelerin ayarlarını ilk kaydında atar — 3.8.0'ın bir
sonraki açılışı onları profillerden yeniden oluşturur. 3.8.0'da kaldırılan bir varsayılan
ortam 3.7.2'de de yoktur.

**Denendiği yerler:** tuhaf durumlar için bir U-Boot benzetimi (env import yok, basit
ayrıştırıcı, crc32 yok, saveenv yok, bir kez yazılabilen değişkenler, anahtarlı otomatik
açılış, taşma, kaybolan karakterler) ve CI'da QEMU'nun 32 ve 64 bit Arm makineleri için
Debian'ın 2019.07, 2021.01, 2023.01, 2024.01 ve 2025.01 U-Boot derlemeleri
(`.github/workflows/bootenv-qemu.yml`).

## CAN hatları

ser2netweb'i çalıştıran bilgisayara takılı bir USB-CAN adaptörü (Linux'ta bir Kvaser Leaf v3
ya da başka bir SocketCAN adaptörü; Windows'ta CANlib üzerinden bir Kvaser ya da python-can'in
tanıdığı başka bir adaptör) ağa bir **CAN hattı** olarak açılabilir: üst çubukta **CAN**. Her
hattın bir sayfası var: canlı trace, kimlikler ve periyotları, gönderme (tek ve periyodik
çerçeveler, gönderme ve ayar kilitleri), bit zamanlamasını canlı değiştirme, istemciler, bu
bilgisayarın CAN sağlık raporuyla birlikte sade bir dille teşhis, bit zamanlaması
hesaplayıcısı, sürücü test araçları, rest-bus simülasyonuyla DBC sinyalleri, alarmlar,
MQTT / Sparkplug B, kayıtlar (bir çerçeve, hata, hat durumu, sinyal ya da seri konsoldaki
bir metinle, öncesindeki saniyelerle başlayan yakalamalar; son çerçeveler bir kayıt dosyası
olarak; sürekli iz kaydı), bir kayıt dosyasını hatta yeniden oynatma, CAN hatlarıyla seri
konsolları çapraz tetikleyicilerle birlikte gösteren bir zaman çizelgesi, hattın trafik
geçmişi ve günlüğü (**Günlük** sekmesi, 3.8.0). Bir admin hat
eklemeden hiçbir şey çalışmaz; gönderme ve ağ servisleri
açılana kadar kapalıdır. Form, adaptörün **sadece dinleyeceğini** (hiçbir çerçeveyi
onaylamaz) mi yoksa **hatta katılacağını** mı açıkça sorar: tek hedefli bir test
tezgâhında, hedefin çerçevelerinin onaylanıp onaylanmayacağını bu seçim belirler. Bir
hattın değişiklikleri (formu, başlatma ve durdurma, sayfasında ayarlanan adaptör ayarları)
varsayılan olarak kaydedilene kadar bir eşlemeninki gibi canlıdır
([Canlı ve varsayılan ayarlar](#canlı-ve-varsayılan-ayarlar)).

Her eşleme gibi her hat da bir **trafik geçmişi** tutar (varsayılan 100 MB): taşıdığı her
çerçeve, bir oturumun gönderdiği her çerçeve ve sonucu (gönderildi, reddedildi, süresi
doldu, başarısız), hattı kimlerin kullandığı (kullanıcısı, adresi, giren ve çıkan
çerçeveleriyle oturumlar) ve hatta ne olduğu (hat durumu ve bus-off, ayarlanan bit
zamanlaması, kilitler, ödünç vermeler, oynatmalar ve diğer işler, canlı değişiklikler,
başlatma ve durdurma; her biri kimin yaptığıyla). Tutamadığı çerçeveler sessizce düşmez,
boşluk olarak sayılır. Geçmişin bir zaman aralığı ya da tek bir oturumu, bir kaydın
oynatılmasıyla aynı oynatma, gönderim kuralları ve kilitlerle, operatör olarak **hatta
yeniden oynatılabilir** (Oynatma sekmesinde *Geçmişten oynat…*):
[`docs/CAN.md`](../CAN.md#traffic-history) (İngilizce).

Geliştirici bilgisayarları hatta **paylaşımlı modda** (aynı anda birçok kişi; roller,
kilitler ve denetim kaydıyla) tarayıcıdan, **`ser2netweb-can`** istemcisiyle ya da mevcut
araçlar için socketcand, SLCAN, cannelloni ve pcapng servisleriyle ulaşır. İstemcide bir
komut (candump gibi `dump`, cansend gibi `send`, `| wireshark -k -i -` için `pcap`, bit
hızı, kilitler), bir python-can arayüzü (`can.Bus(interface="ser2netweb", ...)`: Zephyr'in
twister'ı ve `west flash --runner canopen`, pytest, canopen, udsoncan) ve yerel bir `vcan`'e
(Linux: can-utils, Wireshark, ISO-TP) ya da bir Kvaser sanal kanalına (Windows: CanKing)
köprüler var.
**Özel modda** (deneysel, Linux sunucu) bir operatör USB adaptörün kendisini USB/IP
üzerinden bir süreliğine tek bir bilgisayara ödünç verir (Linux'ta `usbip`, Windows'ta
usbip-win2); oradaki üretici araçları adaptörü o bilgisayara takılıymış gibi kullanır.

İstemci **MIT lisanslı** ayrı bir pakettir:
[`clients/ser2netweb-can`](../../clients/ser2netweb-can/README.md) (Python 3.9+, yalnızca
`websockets` gerekir; README'si İngilizce; PyPI'den:
`pip install "ser2netweb-can[python-can]"`, bir checkout'tan:
`pip install "./clients/ser2netweb-can[python-can]"`). Böylece her test yazılımı onu içe
aktarabilir. Leaf v3 için Linux 6.9 ya da sonrası gerekir; bir SocketCAN arayüzünün bit
hızını değiştirmek için isteğe bağlı root yardımcısı `ser2netweb-helper.service` (ya da
systemd-networkd) gerekir. Gereklilikler, kurulum, iki mod ve her birinin neyi yapıp neyi
yapamadığı, istemci tarifleri, adım adım ödünç verme ve sorun giderme:
**[`docs/CAN.md`](../CAN.md)** (İngilizce). Biri Linux'ta, biri Windows'ta iki Kvaser Leaf v3
aynı hatta denendi: 10 kbit/s'ten 1 Mbit/s'e klasik CAN ve 1 Mbit/s / 8 Mbit/s'e kadar CAN FD
([gösterdikleri](../CAN.md#the-kvaser-leaf-v3-in-practice)).

---

## Trafik geçmişi

Her eşleme ve CAN hattı (her **hat**) bir **trafik geçmişi** tutar: kimin ne zaman ve nereden
bağlandığı, cihaza ne gönderildiği ve ne geri geldiği, hatta ne olduğu (port açıldı ya da hata
verdi, bir ayar değişti ve kim değiştirdi, bir istemci reddedildi ya da atıldı, bir canlı
değişiklik, başlatma ya da durdurma); hat başına bir boyuta kadar döngüsel bir depoda geriye
doğru saklanır: bir hattın geçmişi dolunca önce en eski kayıtları gider. Her hat için açıktır,
yükseltmeden sonra var olanlar için de (varsayılan her biri 100 MB) ve olduğu gibi kalan iz
dosyaları, süreli kayıtlar ve CAN kayıtlarıyla yan yana çalışır.

- **Ne kaydedilir:** her **oturum** (hatta konuşan bir taraf: bir TCP istemcisi, bir telnet /
  RFC 2217 / TLS istemcisi, bir web konsolu, bir REST API gönderimi, bir Modbus TCP ana
  cihazı, dışarı bağlanan bir bağlantı, bir MQTT / Sparkplug yazması, bir küme düğümü, bir CAN
  istemcisi) türü, adresi, kullanıcı ya da token adı, rolü, TLS istemci sertifikası ve
  yazabilip yazamadığıyla; ne zaman, neden bittiği ve ne kadar taşıdığıyla; ns zaman damgalı
  **veri** ve yönü (cihaza: gönderen oturumla; cihazdan: her istemciye ya da Modbus ağ
  geçidinin yanıtları gibi birine); alınan her **CAN çerçevesi** ve gönderilen her biri
  oturumu ve sonucuyla; **hat olayları**; **boşluklar** (kaydedilemeyen trafik ve nedeni) ve
  sistem saatinin sıçramaları (Linux'ta ser2netweb dururken yapılanlar da: aynı açılışta bir
  sonraki başlangıç bulur). Oturum numaraları yeniden başlatmalarda sürer; #0 oturumu
  cihaz tarafıdır.
- **Diskte:** `data/history/<hat>/` (`m-<eşleme kimliği>`, `c-<hat kimliği>`): bağımsız
  sıkıştırılmış bloklardan oluşan, zaman dizinli 4 MB'lık segmentler ve `manifest.json`.
  Yazma trafiği asla bekletmez: kuyruğa alınır, sığmayan (çok yavaş bir disk) bir boşluk
  kaydı olur. Geçmiş, veri diskinin ortak boş alan tabanının (izlerin ve CAN kayıtlarının
  durakladığı yer) üstünde kendine ait bir taban tutar: ortak taban artı diskin %2'si (en az
  64 MB, en fazla 288 MB, hiçbir zaman diskin sekizde birinden fazla değil); böylece
  geçmişler diski doldurduğunda izler, CAN kayıtları ve arşiv hedeflerinin dosyaları yerini
  korur. Bu tabanın altında yer açmak için önce tüm hatların en eski segmentleri silinir, her
  hattın en yenisi kalır (canlı olarak silinmiş bir hattınki de, silme kaydedilene kadar);
  all.log ilk silmeyi, sonra en fazla dakikada bir satırı yazar. Başka bir programın
  doldurduğu disk de aynı şekilde ele alınır: geçmiş ortak tabana yazmak yerine kendi en eski
  segmentlerini siler ve bir hat ancak geçmişten silinecek bir şey kalmadığında duraklar (bir
  boşluk kaydı ne kadarının eksik olduğunu söyler).
- **Özet zinciri:** her segment kendinden öncekinin üzerine bir SHA-256 zincir değeri taşır
  ve her saat her hattın zincir başı satırları da kendi aralarında bir özet zinciri olan
  `data/history/anchors.log` dosyasına, en yeni satırının özeti denetim kaydına yazılır
  (`history_anchors`). Bir
  denetim (Geçmiş sekmesinde **Doğrula**, kendiliğinden her gün,
  `GET /api/v1/history/<hat>/verify`, `ser2netweb history verify`) değiştirilmiş, araya
  konmuş ya da çıkarılmış bir segmenti — ortadakileri ve en yenileri de — bulur: sekme
  **doğrulandı** ya da **N numaralı segmentte bozuk** gösterir (bildirim *history_broken*).
  Veri klasörünü ve denetim kaydını birlikte yeniden yazabilen birine (root) karşı koruma
  değildir.
- **Silinmiş bir eşleme ya da hat** geçmişini tutar (o zamanki adıyla *Ayarlar → Trafik
  geçmişi → Silinmiş hatlar* altında listelenir), bir admin orada silene kadar.

### Geçmiş sekmesi

Panodaki bir eşleme satırında **Geçmiş** (panelin **Trafik geçmişi** sekmesi; eşlemenin
**Günlük** ve **Dosyaya kayıt** sekmelerinin yanında; *Kendi sayfasında aç* `/history/<hat>`
sayfasını verir, oradaki **← Tüm geçmiş** her hattın geçmişine döner) ve bir CAN hattı
sayfasının **Geçmiş** sekmesi (hattın günlüğü sayfanın **Günlük** sekmesindedir):

![Bir Modbus ağ geçidinin Geçmiş sekmesi: Modbus alanları çözülmüş olaylar ve sanal cihaz olarak yeniden oynatma](../screenshots/tr/08-history.png)

- **Başlık:** sınırının ne kadarının kullanıldığı, kapsam ("son 2 g 6 sa": en eski kaydından
  en yenisine), **Doğrula** ile özet zincirinin durumu, kaydedip kaydetmediği (ya da neden
  kaydetmediği) ve **İndir**. Boyut şimdiye kadarki yazma hızıyla bir saatten azını
  kapsıyorsa (yoğun bir CAN hattı) bir ipucu ne kadarını kapsadığını söyler; adminler için
  boyut formuyla birlikte.
- **Oturumlar:** numara, tür, kim (hesap ya da token), adres, açılış, kapanış, süre, gelen ve
  giden bayt (çerçeve), kapanma nedeni. Tıklamak o oturumun olaylarını gösterir. Oturumlarda ve
  olaylarda bir kullanıcının adının yanında nasıl davrandığı yazar: *[yerel hesap]*, *[LDAP]*,
  *[Tek oturum açma (OIDC)]*, *[oturum açmadan]*, *[API token]* ya da *[küme düğümü, hub
  üzerinden]* (başka bir düğümün ilettiği bir çağrı): adı yalnızca bir başkasınınkine benzeyen
  bir hesap (`ali (via hub)`, bir token'ın adı) ayırt edilir.
- **Olaylar:** ms hassasiyetinde zaman (bu tarayıcının saat diliminde ya da UTC), oturum, yön
  (▶ cihaza, ◀ cihazdan; seri↔seri köprüde A → B / B → A), uzunluk ve içerik: hex, metin
  (eşlemenin konsol kodlamasında) ya da ikisi. Oturum açılışları, hat olayları ve boşluklar
  öne çıkar. Süzgeçler: bir zaman aralığı, bir zamana *Git*, bir oturum, bir yön, olay türü
  (trafik, oturumlar, hat olayları ve boşluklar), trafikte metin ya da hex arama, maskesiyle
  bir CAN kimliği. 500'lük sayfalar (**En yeni**, **Daha eski**, **Daha yeni**); **Canlı
  izle** yeni olayları geldikçe, yazıldıktan en çok bir saniye sonra gösterir (iki bakış
  arasında bir sayfadan fazlasını getiren bir hatta en yeni olaylara atlar ve yaklaşık
  kaçını atladığını söyler). Bir sayfa en çok 3 saniye okur: *Aramaya devam et* ileri gider.
  Aynı hatta daha yeni bir sayfanız, hâlâ süren eski sayfanızı bitirir. Bir satır başlatabilen
  ya da metni ters çevirebilen karakterler (denetim karakterleri, satır ayırıcıları, bidi
  denetimleri) `·` olarak görünür.
- **Modbus:** bir Modbus ağ geçidinin çerçeveleri baytlarının altında çözülmüş olarak
  gösterilir (birim, fonksiyon, adres, adet, değerler, bir istisna ve adı, hatalı CRC, bir
  Modbus/TCP çerçevesinin işlem numarası); her istek yanıtıyla eşlenir ve yanıt süresi
  gösterilir. Modbus RTU taşıyan başka bir eşlemede **Modbus’ı çöz** işaretlenir. Yalnızca
  görüntüdür: geçmiş baytları olduğu gibi tutar.
- **Adminler** sekmede hattın boyutunu da (varsayılan, kendi boyutu ya da kapalı) ve **Bu
  geçmişi sil** düğmesini bulur.
- **Yeniden oynatma:** geçmişin yeniden oynatılması varsa (bir eşleme: *Sanal cihaz olarak
  yeniden oynat*; bir CAN hattı: *Trafik geçmişinden yeniden oynat*, operatörler), her oturum
  satırında **Yeniden oynat…**, Olaylar görünümünde **Bu aralığı yeniden oynat…** (gösterilen
  olaylar) bulunur ve yeniden oynatmayı doldurur.

### İndirmeler

**İndir**, Olaylar görünümünün zaman aralığını ve süzgeçlerini alır (gzip isteğe bağlı):

| Biçim | Ne için |
|---|---|
| Metin (`.log`) | ms, UTC farkı, oturum ve adresiyle iz biçimi: `2026-12-12 19:52:07.123+03:00 #3 10.0.0.5:51234 net>ser [8] 01 03 ...`; oturumlar, hat olayları ve boşluklar kendi satırlarında, Modbus ` \| ` ardından çözülmüş |
| CSV | olay başına bir satır: UTC zaman, epoch ns, kayıt, tür, oturum, oturumun türü, kullanıcısı ve adresi, yön, uzunluk, CAN kimliği (candump'ın yazdığı gibi: `123`, `18FF50E5x`) ve bayrakları (FD, BRS, ESI, RTR, ERR), hex, metin, ayrıntılar. BOM'lu UTF-8: bir hesap tablosu onu UTF-8 olarak okur. `=`, `+`, `-`, `@` (tam genişlikli biçimleri de), sekme ya da CR ile, boşluklardan ya da sıfır genişlikli karakterlerden sonra da, başlayan bir metin hücresinin önüne `'` konur; böylece hiçbir hesap tablosu bir cihazın ya da istemcinin baytlarını formül olarak çalıştırmaz; hex sütunu baytları tam olarak tutar |
| JSON Lines | her alan, satır başına bir nesne (betikler, bir SIEM); satır ayırıcıları, bidi ve diğer denetim karakterleri metin biçimindeki gibi `\uXXXX` olarak yazılır, her kayıt tek satırdır |
| pcapng | Wireshark: hat için bir arayüz, her veri kaydı için yönü ve ns zaman damgasıyla bir paket, oturum ve hattın olayları paket yorumlarında; bir CAN hattı SocketCAN çerçeveleri, bir eşlemenin baytları ham yük (`LINKTYPE_USER0`) olarak |
| candump, ASC, TRC, BLF | can-utils, Vector ve PEAK araçları için bir CAN hattının çerçeveleri (biçimin yorum satırı varsa oturumlar ve olaylar yorum olarak; BLF python-can ister). Bir BLF dosyası ilk baytı gitmeden önce veri diskinde bütün olarak yapılır: en çok 500 000 kayıt (daha fazlası için candump ya da ASC alın) ve disk neredeyse doluyken yapılmaz |
| Ham arşiv (`.zip`) | segmentler ve `manifest.json` saklandığı gibi: `ser2netweb history verify <zip>` çevrimdışı denetler, `ser2netweb history export <zip>` dönüştürür |
| Oturumlar (CSV, JSON) | yalnızca oturum listesi, trafik olmadan; oturumların bittiği sırayla (hâlâ açık olanlar sonda) |

Her indirme denetim kaydına yazılır (`history_export`, `api_history_export`: kim, hat, biçim,
aralık, süzgeçler). Sonuna kadar okunamayan bir indirme (hasarlı bir blok, sınırın bu arada
sildiği bir segment) yarıda kesilir: tarayıcı ya da istemci eksik bir indirme bildirir, asla
tam bir indirme değil; all.log `broken off` yazar; `ser2netweb history export` 2 ile çıkar ve
başladığı dosyayı siler.

Geçmişi okumak köprüleri hiç bekletmez: sayfalar, zincir denetimleri ve indirmeler kendi
iş parçacıklarında çalışır; kullanıcı başına aynı anda en çok 2 okuma (sayfalar, zincir
denetimleri) ve 2 indirme, herkes için 8 ve 4; bu 4'ün biri operatörlere ve adminlere
ayrılmıştır. Bir izleyicinin oturum listesi indirmelerinin kendi yerleri vardır (izleyici
başına 1, tüm izleyiciler için 2), böylece bir operatörün yerini hiç tutmazlar; bir Geçmiş:
okuma token'ının tüm çağrıları birlikte en çok 4 okuma ve 2 indirme. Bir indirme,
istemci hepsini alana kadar yerini tutar: istemcisi bir dakika boyunca 1 KB/sn'den azını alan
bir indirme yarıda kesilir (web sunucusu da yaklaşık 10 saniye hiçbir şey almayan bir istemciyi
keser: çok yavaş bir bağlantıda daha dar bir aralık ya da gzip seçin). Sınırların üstündeki bir
çağrı en çok 3 saniye bekler, sonra `429` yanıtlar; Geçmiş sekmesi bunu söyler ve olduğu gibi
kalır (indirmeden önce sorar), başka bir nedenle reddedilen bir indirmede de öyle. Bir olaylar
sayfası en çok yaklaşık 8 MB tutar ve yanıtlar (sonra `next` ile erken biter). Okuma, bir hattın topladığı bloğu hiç erken kesmez (sorgulayan
bir istemci geçmişin daha kısa süre kapsamasına yol açmamalı); bir indirme onu hat başına 5
saniyede en çok bir kez önce yazar, böylece dosya son birkaç saniyeye kadar uzanır.

Geçmişin tüm ağır işleri tek bir işlemci bütçesini paylaşır (3.6.1'den beri): sayfalar,
aramalar, indirmeler, zincir denetimleri, arşiv dosyaları, diğer düğümlerin çağrıları ve
yeniden oynatmalar. Python'un genel kilidi (GIL, her olağan derlemede) olduğu yerde aynı anda
bunlardan biri çalışır. Çalışan her çağrı onun zamanından eşit pay alır (dört indirme dört
pay, bir yeniden oynatma bir pay), hiçbir iş türü aç kalmaz ve köprüleri ve web arayüzünü
çalıştıran olay döngüsü geciktiğinde her biri ona yol verir. Hattı, bir hedefin henüz
almadığı kayıtları silmek üzere olan (`archive_behind` durumundaki) bir hedefin arşiv dosyası
hepsinden önce gelir: kayıt kaybetmek hızlı bir indirmeden daha ağır basar. Testlerde, kayıt
yapan 12 hattın yanında indirmeler, aramalar, arşiv turları, küme okumaları ve bir yeniden
oynatmadan oluşan birleşik bir yük `/healthz`'i 0,3–0,4 sn yerine yaklaşık 60 ms'de
(medyan) tuttu ve köprüler geri kalmadı. Toplu işler işlemciyi yine köprülerle paylaşır: küçük bir
kartta hatlar meşgulken büyük indirmeler daha uzun sürer.

### Kim neyi görür

| | izleyici (viewer) | operatör | admin |
|---|---|---|---|
| Oturumlar, hat olayları, boyut, kapsam, zincir durumu | evet | evet | evet |
| Trafiğin kendisi (baytlar, çerçeveler, Modbus alanları) ve içinde arama | – | evet | evet |
| Oturum listesini indirme | evet | evet | evet |
| Trafikle indirme (diğer her biçim, ham arşiv) | – | evet | evet |
| Boyutlar, varsayılan, açık / kapalı | – | – | evet |
| Bir hattın ya da silinmiş bir hattın geçmişini silme | – | – | evet |

Bir izleyicinin Olaylar görünümü hangi yöne ne kadar gittiğini gösterir, neyin gittiğini asla.
API token'ları rollerine uyar (viewer, operator); **hiçbir token boyut değiştirmez ya da
silmez** (bir adminin token'ı da: bunu bir admin web arayüzünde yapar). **Geçmiş: okuma**
(History: read) kapsamlı bir token (*Ayarlar → REST API token → Diğer token'lar*) her hattın
geçmişini trafiği ve indirmeleri dahil okur, başka hiçbir şeyi okuyamaz (`GET /api/v1/info`
de): bir toplayıcı ya da SIEM için.

### Boyutlar ve ayarlar

*Ayarlar → Trafik geçmişi* (adminler): her hattın tuttuğu boyut (`history.default_mb`, 1 ile
100000 MB arası, varsayılan 100), her hattın kendi boyutu ya da *kapalı* (kaydettikleri
okunabilir kalır), silinmiş hatların geçmişleri ve disk: geçmişlerin ne kadar yer kapladığı,
boyutlarının toplamı ve bu diskin yerinden (geçmişin kendi tabanının üstündeki yerden)
fazlaysa bir uyarı. Bir hattın ayarı Geçmiş
sekmesinde de vardır. Boyutlar eşleme formunda ya da eşlemenin REST çağrılarında yoktur: bir
eşlemeyi değiştiren operatör geçmişini kapatamaz ya da küçültemez. Her değişiklik hemen
`config.json`'a yazılır (canlı değişiklik değildir), hattın geçmişine ve denetim kaydına
yazılır (`history_default`, `history_line`, `history_clear`, `history_delete`); boyutu
küçültmek en eski kayıtları hemen siler.

![Ayarlar → Trafik geçmişi: varsayılan boyut, her hattın boyutu, geçmişlerin diskte kapladığı yer](../screenshots/tr/09-settings-history.png)

100 MB ne kadar yeter (ölçülmüştür; sıkıştırılabilen veri daha uzun yeter):

| Hattaki trafik | Diskte | 100 MB yaklaşık |
|---|---|---|
| Bir GPS alıcısı: saniyede 2 NMEA cümlesi | 30 B/sn | 5 hafta |
| Modbus RTU: saniyede 10 sorgu | 170 B/sn | 7 gün |
| CAN: saniyede 1000 çerçeve (500 kbit/s'in yaklaşık %35'i) | 3,5 KB/sn | 8 saat |
| 115200 baud, iki yönde yarı yüklü, sıkıştırılamayan veri | 12 KB/sn | 2 saat |
| Kimsenin kullanmadığı bir hat | yalnızca oturumlar ve olaylar | aylar |

Yükseltmeden sonra bir admin panoda bir kez bir bildirim görür: geçmiş kaydı açık ve
boyutları bu düğümün diskinde ne kadar yer ayırıyor; *Ayarlar → Trafik geçmişi* bağlantısıyla.

### REST API ve komut satırı

`/api/v1/history` (API 1.10.0, özellik `traffic-history`): hatlar; `.../<hat>/sessions`,
`.../events` (süzgeçler `from`, `to`, `session`, `dir`, `type`, `q`, `qhex`, `can_id`,
`can_mask`, `cursor`, `limit`, `order` ve `text=1`, `modbus=1`), `.../export?format=...`,
`.../verify`. Zamanlar RFC 3339 ya da epoch ns'dir. Ayrıntılar: [REST API](#rest-api) ve
`openapi.json`.

```bash
# bir eşlemenin son bir saatlik trafiği metin olarak, Modbus çözülmüş
curl -H "Authorization: Bearer $TOKEN" -o plc.log \
  "http://HOST:8080/api/v1/history/m-<eşleme kimliği>/export?format=text&modbus=1&from=2026-12-12T18:00:00Z"
# indirilmiş bir ham arşivi çevrimdışı denetle ve Wireshark için pcapng'ye dönüştür
ser2netweb history verify plc.zip
ser2netweb history export plc.zip --format pcapng -o plc.pcapng
```

`ser2netweb history verify <klasör | data/history | zip> [--anchor METİN] [--json]` bir hattı,
her hattı ya da bir arşivi denetler (`--anchor` ile denetim kaydındaki bir zincir başına göre;
`--json` sonucu JSON olarak yazar; çıkış durumu 0 sağlam, 1 bozuk, 2 okunamıyor);
`ser2netweb history export <klasör | zip> --format BİÇİM [--from --to --session --dir --type
--text --hex --can-id --can-mask --modbus --content hex|text|both --encoding KODLAMA --utc
--gzip -o DOSYA]` her indirme biçimini yazar (`--content` ve `--encoding`: metin biçiminde
baytlar onaltılık, metin ya da ikisi birden, ve metnin kodlaması, bir eşlemenin konsolundaki
gibi).

### Arşiv hedefleri

*Ayarlar → Trafik geçmişi → Arşiv hedefleri…* (adminler) her hattın geçmişini başka
yerlerdeki klasörlere ve sunuculara dosya dosya gönderir; böylece geçmiş, hattın döngüsel
deposunun tuttuğundan daha uzun ve bu düğümün dışında da saklanır. Her hedef:

![Arşiv hedefleri: ilk yüklemesi yapılmış bir klasör ve zamanını bekleyen bir SFTP sunucusu](../screenshots/tr/11-archive.png)

| Tür | Nereye | Notlar |
|---|---|---|
| Klasör | bu bilgisayarın bir klasörü: bir disk, bağlanmış bir SMB ya da NFS paylaşımı; Windows'ta bir UNC yolu da (`\\sunucu\paylaşım\klasör`) | ser2netweb'in çalıştığı hesap oraya yazabilmeli. Dosyalar `0640` olur, hiçbir zaman klasörün dışına yazılmaz: hiçbir klasör bir sembolik bağlantı (ya da bir Windows junction'ı) üzerinden oluşturulmaz, geçici bir adda bırakılmış bir bağlantı ya da ikinci bir sabit bağlantı reddedilir. Windows'ta yalnızca bir sürücü yolu (`D:\arsiv`) **Hizmet hesabıyla kimlik doğrula** olmadan kullanılabilir; bir UNC yolu (`\\?\UNC\…` da) için işaretlenmeli: Windows o sunucuda bu bilgisayarın kendi hesabıyla oturum açar; yalnızca kendi sunucularınızdan birini gösterin. Sürücüsü ya da sunucusu olmayan bir yol (`\arsiv`, `/arsiv`) hiçbir Python sürümünde tam yol sayılmaz |
| SFTP | SSH üzerinden bir sunucu; parola ya da özel anahtar (OpenSSH, parolalı da, ya da PEM) | **ana makine anahtarı sabitlenir**: *Bağlantıyı sına* sunucunun parmak izini gösterir, bir admin onu sunucunun kendisindekiyle (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`) karşılaştırıp onaylar; ondan önce hiçbir şey gönderilmez, sonradan başka bir anahtar gösteren sunucu yeni anahtarı hedefin formunda, parola ve anahtarlar yeniden yazılarak onaylanana kadar reddedilir (ve bu söylenir; saklanan bir sır yalnızca onaylandığı sunucuya gider). SSH ajanı, `~/.ssh/config` ve Kerberos kullanılmaz. Kendi iş parçacığında, olay döngüsünün dışında çalışır. `asyncssh` ve `bcrypt` gerekir (`pip install "ser2netweb[sftp]"`; çalıştırılabilir dosyalarda, imajda ve paket depolarındaki `.deb`/`.rpm` paketlerinde ikisi de vardır; Homebrew `bcrypt` olmadan `asyncssh` içerir, bu yüzden parolalar, şifresiz OpenSSH anahtarları ve PEM/PKCS#8 anahtarları orada çalışır; yalnızca bir SFTP hedefi kullanıldığında yüklenir) |
| FTPS | açık TLS'li FTP (`AUTH TLS`), veri kanalı da korunur; örtük FTPS (990 numaralı port) desteklenmez | sertifika sistemin CA'larına ya da bu bilgisayardaki bir CA dosyasına (özel bir CA) göre denetlenir |
| FTP | düz FTP | yalnızca **Bu ağa güveniyorum** ile: parola ve dosyalar ağdan açık olarak geçer |
| SMB | bir kullanıcı adı ve parolayla bir Windows ya da Samba paylaşımı (`paylaşım/klasör`; hiçbir zaman bu bilgisayarın kendi oturumu kullanılmaz) | *Bu ağa güveniyorum* işaretlenmedikçe SMB 3 şifrelemesi zorunludur. DFS yönlendirmeleri izlenmez: klasörü tutan sunucuyu ve paylaşımı yazın. `smbprotocol` gerekir (`pip install "ser2netweb[smb]"`; çalıştırılabilir dosyalar, imaj, `.deb`/`.rpm` ve Homebrew bunu içerir). Şimdiye kadar yalnızca benzetimli bir sunucuya karşı denendi: gerçek Windows ve Samba sunucularıyla ilgili bildirimler memnuniyetle karşılanır |
| WebDAV | bir `https://` klasörü (Nextcloud, ownCloud, bir NAS) | TLS üzerinden temel kimlik doğrulama; MKCOL, PUT, üzerine yazmayan MOVE |
| S3 uyumlu | AWS S3, MinIO, Ceph, Wasabi, Backblaze B2, Cloudflare R2 …: uç nokta, bölge, kova, anahtar öneki, erişim anahtarı ve gizli anahtar | istekler AWS Signature Version 4 ile imzalanır; path-style ya da virtual-hosted adresleme. Her PUT koşulludur (`If-None-Match: *`), böylece bir nesne hiçbir zaman değiştirilmez; yalnızca yazabilen bir anahtarla da (`s3:PutObject`; onun `HEAD` isteği 403 alır, bu "yok" sayılır) ve SHA-256'sını taşır (`x-amz-meta-sha256`): yanıtı kaybolduğu için yeniden gönderilen bir PUT kendi nesnesini tanır. Yalnızca yazabilen bir anahtarla bu anlaşılamaz, dosya başka bir adla yeniden gider (bir kopya, asla bir boşluk değil). Bu başlığı yok sayan bir depo (eski bir Ceph ya da MinIO) aynı adlı bir nesneyi değiştirir: böyle bir anahtara `s3:GetObject` de verin ki alınmış bir ad görülsün. Her dosya tek bir PUT ile gider (çok parçalı yükleme yok): deponun tek bir PUT için sınırı (AWS S3'te 5 GB) en büyük dosyadır |

Paketi eksik bir tür, onu kuran komutla birlikte kullanılamaz olarak listelenir.

**Bir klasör hedefinin kullanabileceği klasörler** (3.6.1'den beri): varsayılan olarak
hesabın yazabildiği her klasör. Makineyi işleten kişi bunu bir klasör listesine (ve
içlerindekilere) daraltabilir; bu `config.json`'da ya da ortamda yapılır, web arayüzünden
ya da REST API'den hiçbir zaman yapılamaz; böylece web arayüzünün bir admini arşivi sistemin
kendi klasörlerine yöneltemez:

```json
"history": {"archive": {"allowed_folders": ["/mnt/archive", "/srv/s2n"], "destinations": []}}
```

ya da `SER2NETWEB_ARCHIVE_FOLDERS=/mnt/archive:/srv/s2n` (Windows'ta `;` ile ayrılır:
`D:\arsiv;\\nas\paylasim\s2n`); bu değişken ayarlı ve boş değilse `config.json`'ın
önüne geçer. Bir klasör listeyle ikisi de çözüldükten sonra karşılaştırılır: sembolik
bağlantılar ve Windows junction'ları izlenir, `..` çıkarılır; Windows'ta büyük/küçük harf,
`/` ya da `\` ve `\\?\` / `\\?\UNC\` önekleri fark etmez (bir paylaşım
`\\sunucu\paylaşım\…` olarak). Listenin dışındaki bir hedef kaydedilirken ya da
sınanırken nedeni ve listeyle reddedilir; listenin bir değişikliği (ya da artık başka yere
giden bir bağlantı) dışarıda bıraktığı kayıtlı bir hedefin sonraki turu aynı nedenle
başarısız olur ve dosyaları oraya hiç yazılmaz. Tam yol olmayan bir girdi log'da bir notla
atlanır; hiçbir girdisi kalmayan bir liste hiçbir klasöre izin vermez. Web arayüzü arşiv
hedeflerini kaydederken ve bir yapılandırma yedeği geri yüklenirken bu ayar olduğu gibi
kalır.

- **Dosyalar:** seri ve ağ hatları için bir biçim (metin, CSV, JSON Lines, pcapng, ham arşiv)
  ve CAN hatları için bir biçim (candump, ASC, TRC, BLF ya da aynıları), gzip (ham arşiv
  hariç), her hat ya da seçilenler (*her hat* ile silinmiş bir hattın geçmişi de). Bir dosya
  `data/history/.archive-tmp` içinde hazırlanır ve yazılırken gzip ile sıkıştırılır; geçmişin
  saklandığı haliyle en fazla 256 MB'ını ve yazıldığı haliyle en fazla 256 MB tutar (orada
  kesilen bir dışa aktarım sonraki dosyada sürer). Veri diskini (diğer hedeflerin dosyalarıyla
  birlikte) ortak boş alan tabanının ve bir çalışma payının (32 MB, küçük bir diskte daha az)
  altına indiremez. Bu yer, geçmişin ortak tabanın üstünde tuttuğu tabanın içindedir ve geçmiş
  hazırlanan dosyaları boş sayar: geçmişler diski doldurduğunda da arşivleme sürer ve hiçbir
  zaman geçmişe yer açmak için kayıt sildirmez; yer yoksa tur başarısız olur ve ne kadar boş
  olduğunu söyler. Bir BLF dosyası
  en fazla 500 000 kayıt tutar (gönderilmeden önce bütün olarak hazırlanır; kalanı sonraki
  dosyaya gider). Dosyalar arşivin kendi iş parçacıklarında hazırlanır ve gönderilir; Geçmiş
  sekmesinin ya da seri portların kullandıklarında asla.
- **Ne zaman:** saatlik (varsayılan; tam saatten bir iki dakika sonra), günlük (yerel gece
  yarısından sonra) ya da bir hattın bir segmenti kapandığında. Zamanlama ne olursa olsun,
  **hedefin henüz almadığı kısım hattın boyutunun yarısına ulaştığında hat hemen yükler**;
  *Şimdi yükle* hemen gönderir. Yedekler işaretliyse `config.json`'daki bir değişiklik bir
  sonraki denetimde bir yedek gönderir.
- **Boşluk yok, çakışma yok:** bir hedef her hat için aldığı son kaydın numarasını ve hattın
  geçmişinin kimliğini tutar (`data/history/archive.json`) ve her yükleme hemen onun ardından
  başlar, yeniden başlatmadan sonra da. Bir dosyanın her denemesinden önce adı, kayıtları ve
  SHA-256'sı da oraya yazılır: kaybolan bir yanıttan ya da bir çökmeden sonraki tur dosyayı
  yerinde bulur (boyutu tam tutarsa) ve onu yeniden göndermek yerine tamamlar; boyutu
  söylemeyen bir sunucuya dosya yeniden gönderilir (bir boşluk yerine bir kopya). Bozulup
  yeniden yazılan bir `manifest.json` aynı geçmiştir (segmentleri aynıdır), hiçbir şey iki kez
  gönderilmez. Yeniden başlayan bir
  geçmiş — geçmişi silinip yeniden açılan bir hat, geri yüklenen bir yapılandırmanın geri
  getirdiği bir eşleme ya da CAN hattı kimliği, kaybolan bir geçmiş klasörü: kayıt
  numaraları yeniden başlar — ilk kaydından itibaren gönderilir ve sonraki dosya bunu söyler
  ("history began again"). Ham arşiv, segment kapandığında segment segment gönderilir
  (böylece `ser2netweb history verify` her zip'i tek başına doğrular): sessiz bir hattın ham
  arşivi, segmenti kapanana kadar hiçbir şey göndermez (hedef *segmentin kapanmasını
  bekliyor* gösterir). Bir hedefin biçimini
  değiştirmek aynı kayıttan devam eder (metinden sonra ham arşiv, değişikliğin düştüğü
  segmenti bütün olarak gönderir).
- **Her hat kendi başına:** neden ne olursa olsun başarısız olan bir hat (hedefin reddettiği
  bir klasör, dolu bir kota, paketi eksik bir biçim) diğerlerini durdurmaz: hedef *bazı hatlar
  başarısız* durumunu (REST API'de `state` `partial`) hat ve nedeniyle gösterir ve o hat için art arda üçüncü başarısızlıktan
  itibaren *archive_failing* gönderir (sürdüğü sürece en fazla günde bir kez). Hat ardından kendi bekleme süresini bekler (30 sn, 1, 2,
  5 … 30 dakika): bu sırada yeniden hazırlanmaz, süre dolunca zamanlama ne olursa olsun kendi
  turu onu yeniden dener (sayfa ne zaman olacağını söyler; *Şimdi yükle* hemen dener). BLF için `python-can` gerekir: o yoksa biçim
  hedef kaydedilirken reddedilir.
  Geçmişin geçebilecek bir nedenle okunamadığı bir dosya (dosya tanıtıcısı kalmamış, dosyayı
  başka bir program tutuyor, bir zaman aşımı) hiç gönderilmez: hat o turda başarısız olur,
  yerini korur ve bekleme süresinden sonra yeniden denenir; hiçbir şey atlanmaz. Dosyası
  beklerken ya da hazırlanırken hattın sildiği kayıtlar (boyutu ya da azalan disk için en eski
  segmenti) aşağıdaki gibi kaçırılmış olarak belirtilir, hiçbir zaman dosyada varmış gibi
  gösterilmez. Yalnızca baytları bozuk olan, emin olmak için yeniden okunan bir blok atlanır:
  ondan önceki kayıtlar gider, kayıtları sonraki dosyada (ve `.sha256`'sında) belirtilir,
  durumda sayılır (`damaged`) ve loglanır; arşiv ondan sonra devam eder. Dosyalar teker teker
  hazırlanır (bir dosyanın disk yeri beklerken değil, hazırlanırken ayrılır), böylece
  hazırlanmaları seri köprüleri hiçbir zaman bekletmez; gönderilmeleri paralel yürür.
- **Ulaşılamayan bir hedef** (ya da hiçbir hattın gitmediği bir hedef) zamanlaması ne olursa
  olsun 30 sn, 1, 2, 5, 10, 20 dakika sonra ve ardından her 30 dakikada bir kendi turuyla
  yeniden denenir (bir değişiklik bir sonraki denetimde dener; beklemeler geri ya da ileri
  alınan bir saatin etkilemediği bir saatle sayılır; bekleyen bir yeniden deneme yeniden
  başlatmadan sonra da sürer); art arda üçüncü başarısızlıktan itibaren *archive_failing*
  bildirimini, sürdüğü sürece en fazla günde bir kez, gönderir. En eski kayıtları gitmek
  üzere olan bir hat (en eski segmenti bir hedefin almadığı kayıtları tutuyor ve hat
  boyutuna iki segmentten az kalmış ya da veri diski, tüm hatların en eski segmentlerinin
  silindiği geçmiş tabanına yakın) *archive_behind* gönderir ve zamanlamadan bağımsız olarak
  hemen yükleme yapar. Bir hattın gönderilmeden sildiği kayıtlar bir sonraki denetimde sayılır
  (hedefin durumu: *kayıt gönderilmeden silindi*; `ser2net_archive_missed_records_total`) ve
  *archive_behind* ile bildirilir, sonra bir sonraki dosyada belirtilir (bir `.sha256` satırı
  ve bir metin dosyasının ilk satırı) ve hattın geçmişine bir boşluk kaydı olarak yazılır.
  Sayı ve hangi kayda kadar sayıldığı `data/history/archive-missed.json`'da tutulur: yeniden
  başlatma aynı kayıtları ne yeniden sayar ne yeniden bildirir. Hedefin uyarısı, yeniden
  başlatmadan sonra da, bir admin yanındaki *Onayla*'ya basana kadar kalır (denetim kaydına
  onaylanan sayıyla `archive_missed_ack` olarak yazılır; sonraki bir yükleme onu kaldırmaz,
  kayıtlar yine kayıptır). Sayı durumda ve metrikte kalır; bir sonraki silinme uyarıyı kendi
  sayısıyla yeniden gösterir ve hemen *archive_behind* ile bildirilir. Bir sunucunun yanıtı duruma ve bildirimlere
  yalnızca sınıflandırılmış olarak girer (reddedildi, yanıt yok, bir FTP yanıt kodu, bir HTTP
  durumu, bir S3 hata kodu), hiçbir zaman sunucunun kendi metniyle.
- **Hedefte:** her dosya önce geçici bir adla yazılır (`.<ad>.<belirteç>.part`; bu düğümden o
  dosyanın her denemesi için aynıdır; hiçbir şeyi değiştirmeden yerine yeniden adlandırılır;
  S3 nesneleri zaten bütün olarak görünür) ve yanına bir **`<dosya>.sha256`** konur:
  `sha256sum -c <dosya>.sha256`'nın denetlediği biçimde SHA-256'sı, ardından açıklama
  satırları: hat, dosyadaki kayıtlar ve zamanlar, biçimi, yükleme anındaki hattın **zincir
  başı** (denetim kaydındaki `history_anchor`'ın bağımsız bir kopyası: `ser2netweb history
  verify --anchor "<chain head: sonrasındaki metin>" data/history/<hat>` hatta o zamandan beri
  neyin kesildiğini ya da değiştiğini bulur) ve arşivlenmeyen kısım. **ser2netweb oradaki
  hiçbir dosyayı silmez ya da üzerine yazmaz**: alınmış bir ad `-2`, `-3` … alır; hedefin
  boyutunu sınırda tutmak hedefe kalmıştır (bir yaşam döngüsü kuralı, bir temizlik işi).
  Başarısız bir denemenin bıraktığı geçici dosyanın üzerine aynı dosyanın sonraki denemesi
  yazar; adının alınmış olduğu anlaşılan bir geçici dosya silinir (yalnızca belirtecinin
  işaretlediği, bu düğümün kendi geçici dosyaları silinir).
- **Dosya adları:** şu alanlarla bir şablon: `{node}` (bu düğümün adı), `{host}`, `{line}`
  (eşlemenin ya da hattın adı), `{line_id}`, `{port}` (seri port, `ttyUSB0`, ya da CAN kanalı),
  `{tcp}` (bir eşlemenin TCP portu), `{kind}` (`mapping` ya da `can`), `{date}` (`2026-12-13`),
  `{time}` (`095800`), `{start}` ve `{end}` (ilk ve son kayıt, `20261213-095800`),
  `{date:<strftime>}` (`{date:%Y/%m}` iki klasör oluşturur), `{utc_date}`, `{utc_time}`,
  `{seq}` (dosyanın bu hedef ve hat için numarası, `000042`) ve `{ext}` (`log`, `csv.gz`,
  `zip` …); serbest metin, alt klasörler için `/`. Bir ad her zaman biçiminin uzantısıyla
  biter (şablon onunla bitmiyorsa `.{ext}` eklenir). Zamanlar bu düğümün yerel saatidir (UTC
  için `utc_*` alanları). Her yerde güvenli olmayan karakterler `_` olur (`..` ve Windows'un
  ayrılmış adları da); uzunluklar UTF-8 bayt olarak sayılır (bir alanın metni en fazla 64, bir
  klasörün adı 240, bir dosyanınki 200: daha uzun bir adın ortası çıkarılır, başı, zamanları
  ve uzantısı kalır). Form, adın şu an ne olacağını gösterir. Varsayılan:
  `{node}/{line}/{date}/{line}_{port}_{start}_{end}.{ext}`.
- **Yapılandırma yedekleri:** bir hedef yapılandırmayı da alabilir (`config.json`, her
  değiştiğinde; indirilen bir yedekte olduğu gibi oturum anahtarı `secret_key` olmadan),
  **yalnızca şifrelenmiş olarak**: önce bir **yedek parolası** belirleyin (en az 10 karakter).
  scrypt onu birbirinden bağımsız iki anahtara dönüştürür (HKDF): bir X25519 anahtar çifti ve
  bir kimlik doğrulama anahtarı. ser2netweb **açık anahtarı ve kimlik doğrulama anahtarını**
  saklar, parolayı unutur: her yedek açık anahtara şifrelenir (her biri için yeni bir X25519
  anahtarı, `age` gibi); AES-256-GCM anahtarı kimlik doğrulama anahtarından da türetilir,
  başlığın tamamı bağlanır; yedek `{node}/config/{node}_config_<UTC tarih>_<UTC
  saat>.json.enc` olarak (anahtarları adlandıran ama hiçbirini tutmayan `.sha256`'sıyla)
  gönderilir. Böylece ne bu düğüm ne de yapılandırmasının bir kopyası (`config.json`,
  `backups/`, indirilen bir yedek) bir yedeğin şifresini çözebilir, bir hedefteki yedekleri
  okuyabilen biri de (her başlık açık anahtarı gösterir) çözülebilen bir yedek üretemez.
  **Bir yedeği yalnızca parola çözer**: onu yedeklerden ayrı, güvenli bir yerde saklayın (bir
  parola yöneticisi, mühürlü bir zarf); o olmadan kimse, ser2netweb de, bir yedeği okuyamaz.
  Her yedeğin başlığı düğümü (`instance_id`), ne zaman yapıldığını ve numarasını (düğümün
  yedeklediği her `config.json` değişikliğinde büyür, saniye olarak Unix zamanından hiç küçük
  olmaz, böylece hiç baştan başlamaz) doğrulanmış olarak taşır; böylece
  daha yeni bir adla konmuş eski bir yedek ayırt edilir:

  ```bash
  ser2netweb backup decrypt node-a_config_2026-12-13_095800.json.enc   # parolayı sorar
  ser2netweb backup decrypt DOSYA.json.enc -o config.json --passphrase-file parola.txt
  # → config.json: …, backup #12 of node 4157e0c2a1b9d3f0, made 2026-12-13T10:58:00+01:00
  #   (aynı düğümün daha sonra yapılmış bir yedeği yanındaysa bir NOTE da)
  ```

  Parolayı değiştirmek iki anahtarı da yeniler ve yapılandırmayı onlarla yeniden gönderir
  (önceden gönderilen yedekler eski parolayla açılmaya devam eder); kaldırmak her hedefin
  yedeklerini durdurur. Bir yapılandırma yedeği, hedefe ulaşılabildiği her zaman gider, her hat
  başarısız olduğunda da. Yerel bir yedeği geri yüklemek (Ayarlar → Yapılandırma yedekleri)
  arşiv hedeflerini ya da yedek parolasını, trafik geçmişi ayarları işaretli olsa bile, hiçbir
  zaman geri getirmez: oldukları gibi kalırlar.
- **Kimlik bilgileri** (parolalar, özel anahtarlar ve parolaları, S3 gizli anahtarları)
  `config.json`'da oradaki diğer sırlar gibi tutulur; hiçbir sayfada gösterilmez, REST API
  tarafından yanıtlanmaz (biri belirlenmişse `********`; birini boş bırakan bir form ya da PUT
  onu korur) ve hiçbir loga yazılmaz. **Saklanan bir sır yalnızca kaydedildiği hedefe gider:**
  tür, sunucu, port, URL, hesap, klasör, kova, bölge, CA dosyası, *Bu ağa güveniyorum* ya da
  *Hizmet hesabıyla kimlik doğrula* değiştiğinde — formda, REST API'de ya da formun
  *Bağlantıyı sına*'sında — saklanan her sır yeniden yazılmalıdır. *Bağlantıyı sına* bağlanır,
  oturum açar ve klasörü denetler (yoksa oluşturur; hiçbir dosya yazmaz); her admin için
  dakikada en fazla 6 sınama. Onaylanmış bir SFTP ana makine anahtarı değiştiğinde de sırlar
  yeniden yazılmalıdır. Bir hedefin her değişikliği, her sınama, onaylanan bir ana makine
  anahtarı, parola, *Şimdi yükle* ve *Onayla* denetim kaydındadır (`archive_add`,
  `archive_change`, `archive_delete`, `archive_test`, `archive_host_key`, `archive_passphrase`,
  `archive_upload`, `archive_missed_ack`).
- **Metrikler:** hedef başına `ser2net_archive_up`, `ser2net_archive_failures`,
  `ser2net_archive_last_success_timestamp_seconds`, `ser2net_archive_files_total`,
  `ser2net_archive_uploaded_bytes_total`, `ser2net_archive_missed_records_total`; hedef ve hat
  başına `ser2net_archive_unsent_bytes` ve `ser2net_archive_behind`.
- **REST API:** `/api/v1/history/archive` (özellik `history-archive`): hedefleri ve
  durumlarını bir admin token'ıyla okuma; bir hedefi değiştirmek, sınamak ya da çalıştırmak
  yalnızca bir adminin web oturumuyla olur, hiçbir token yapamaz. Bkz. [REST API](#rest-api).

### Diğer düğümler ve Tüm geçmiş

Her düğüm kendi hatlarının geçmişini tutar; her düğüm diğerlerininkini de kendi üzerinden
okuyarak gösterir:

![Tüm geçmiş: bu düğümün ve bir LAN cluster düğümünün hatları](../screenshots/tr/10-history-overview.png)

- **LAN cluster** (cluster açıkken): cluster panelinde bir cluster düğümünün eşlemesindeki
  **Geçmiş**, o hattın Geçmiş sekmesini açar (`/history/nodes/<düğüm kimliği>/<hat>`):
  oturumları, olayları, Doğrula ve indirmeleriyle. Bunlar hattın sahibi olan düğümden,
  burada işlem yapan kullanıcıyı ve rolünü bildiren imzalı cluster istekleriyle (2.8'in ham
  anahtarıyla asla) istenir; **o düğüm onlara kendi kurallarını uygular** — bir viewer orada
  da trafik almaz — ve bir indirmeyi denetim kaydına `cluster-peer:<bu düğüm>/<kullanıcı>`
  olarak yazar. Bağlantıya dikkat: düz HTTP sunan cluster düğümleri başka bir düğümün
  hattının trafiğini (yazılan parolalar dahil), eşlemelerin ayarlarını zaten taşıdıkları gibi,
  ağda açık metin olarak taşır — bunun önemli olduğu yerde cluster düğümlerinde *Admin TLS*'i
  açın.
- **Uzak düğümler** ([Filo güncellemeleri](#filo-güncellemeleri)'nde adres ve token'la
  eklenenler): geçmişleri, bu düğümün onlar için tuttuğu token'la, onlar için onaylanan
  sertifika üzerinden (düz HTTP yalnızca *Bu ağa güveniyorum* ile) ve **yalnızca o token'ın
  orada Geçmiş: okuma kapsamı varsa** okunur (token'ı düğüm üretirken ekleme penceresinde
  işaretleyin ya da sonra o düğümde token'a yerinde ekleyin: *Ayarlar → REST API token'ı →
  Kapsamlar…*). Kapsamı olmayan bir token — 3.5'in *Filo güncellemeleri* için yapıştırılmış bir
  viewer, operator ya da admin token'ı — ondan hiçbir şey okuyamaz: Tüm geçmiş token'ın
  geçmişi okuyamadığını söyler (ona orada kapsamı verin ya da düğümü yeniden kaydedin). Her
  istek burada işlem yapan kullanıcıyı bildirir (`X-Ser2net-Acting-User: <bu düğüm>/<kullanıcı>`):
  o düğüm bunu bir indirmeyle birlikte denetim kaydına bir beyan olarak işaretleyerek yazar
  (`claimed by the calling node: "…"`; onun denetlediği token'dır ve yalnızca Geçmiş: okuma
  kapsamlı bir token'ın beyanı yazılır) ve böyle her kullanıcıya okumaları ve indirmeleri
  arasında kendi yerlerini ve kendi süren aramalarını verir — bir token'ın beyanlı ya da
  beyansız tüm çağrıları birlikte token'ın yerleri kadar (4 okuma, 2 indirme: ad bir beyandır)
  ve o düğümün operatörlerine ve adminlerine ayırdığı indirme yeri onlarda kalır.
- **Bu düğüm de kendi kullanıcısının rolünü uygular**: buradaki bir viewer başka bir düğümün
  trafiğini görmez (bayt yok, onlarda arama yok, yalnızca oturum listesi indirilir), token
  okuyabilse bile; operatörler ve adminler (ve burada Geçmiş: okuma kapsamlı bir token) orada
  olduğu gibi görür. Boyut ve silme düğümün kendisinde değiştirilir. Açık erişimli bir
  ziyaretçi (oturum açmadan) yalnızca bu düğümün geçmişini görür. Diğer düğümlerin adresleri,
  sürümleri ve hataları (*Filo güncellemeleri* sayfasının adminlere gösterdiği envanter:
  değişen bir sertifika, reddedilen bir bağlantı, token'ın orada yapabildikleri) her yanıtta
  burada da adminler içindir: diğerleri adlarını, durumlarını ve sade bir nedeni görür.
- **İndirmeler geldikçe aktarılır**, burada asla bütün olarak tutulmaz: bir cluster
  düğümünden, her parçası imzalı ve aktarılmadan önce denetlenen bir akış olarak
  (değiştirilmiş bir parça asla aktarılmaz), uzak bir düğümden onun sabitlenmiş TLS'i
  üzerinden, aynı biçimde canlı tutma çerçeveleriyle (dakikalarca bir şey bulamayan süzülmüş
  bir indirme sürer). Yolda bozulan bir indirme — değiştirilmiş, kesilmiş, sahibi olan düğüm
  yarıda hata vermiş — bozuk biter (tarayıcı başarısız olduğunu gösterir), asla tamamlanmış bir
  dosya olarak değil. Bir düğüm üzerinden aynı anda en çok 8 indirme geçer, bunların en çok
  3'ü bir kullanıcının ya da token'ın (sonra `429`). İki düğümün denetim kaydında da yer alır
  (buradaki `history_export` düğümü adlandırır).
- **3.6.0 öncesi bir düğümün** okunacak geçmişi yoktur: hattının sayfası ve Tüm geçmiş
  *Geçmiş için <düğüm> üzerinde 3.6 gerekir* der (REST: `501 old_node`).

Üst çubuktaki **Tüm geçmiş** (`/history`; 3.8.0 öncesinde *Geçmiş* bağlantısı ve *Geçmişe
genel bakış* sayfası) her düğümün — bu düğüm,
cluster'ınkiler ve uzak düğümler — her hattını gösterir: düğümü, türü, sınırından kullanılan boyutu,
kapsamı, özet zinciri durumu ve **son arşivi** ile (bir [arşiv hedefine](#trafik-geçmişi) son
yükleme, varsa; yoksa boş). Silinen hatlar işaretlenir, okunamayan bir düğüm nedeniyle
adlandırılır. Bir hat, Geçmiş sekmesini açar. **Oturumlarda ara**, her düğümdeki oturumları
adrese, kullanıcıya, türe ve zaman aralığına göre bulur — kim hangi hatta, nereden ve ne zaman
konuştu, trafiğin kendisi asla — en yeniden başlayarak, her biri hattına bağlantılı.

### Metrikler ve bildirimler

`/metrics` her hat için `ser2net_history_bytes`, `ser2net_history_limit_bytes`,
`ser2net_history_coverage_seconds`, `ser2net_history_recording`, `ser2net_history_paused`,
`ser2net_history_chain_ok` (denetlendikten sonra) ve açılıştan beri
`ser2net_history_written_bytes_total`, `ser2net_history_gaps_total` ve
`ser2net_history_dropped_total{unit="bytes|frames|records"}` verir. *history_paused* (bir
hattın geçmişi yazılamıyor), *history_gap* (kaydedemediği trafik) ve *history_broken* (özet
zinciri) bildirimleri *Ayarlar → Bildirimler*'de işaretlenene kadar kapalıdır.

**Kişisel veri:** geçmiş kullanıcı adlarını, istemci adreslerini ve operatörler ile adminlerin
görebileceği şekilde trafiği olduğu gibi tutar; bir cihaza yazılan parolalar dahil (hiçbir şey
maskelenmez). Bkz. [PRIVACY.md](../PRIVACY.md); bu fazlaysa bir hat için kapatın ya da
küçültün.

---

## REST API

Tarayıcı arayüzünün yanında, otomasyon için JSON bir API (`/api/v1`). Kimlik doğrulama
`Authorization: Bearer <token>` ile yapılır; token'ı **Ayarlar → REST API token'ı** bölümünden
üretin (yalnızca bir kez gösterilir). Tam tanım: `GET /api/v1/openapi.json`.
**Kendi token'larınız:** **Ayarlar → Erişim token'ları** bölümünde giriş yapmış her hesap
kendine token üretir (bir betik, `ser2netweb-can` istemcisi için): böyle bir token sizin
adınıza, şu anki rolünüzle ve en fazla ona verdiğiniz rolle çalışır; denetim kaydı sizi ve
token'ı gösterir (`alice (token:laptop)`). İptali oradan yapılır; hesabı silmek token'larını
da siler, bu token'ları tanımayan bir sürüm (3.1 ve öncesi) onları atar. Bir admin
herkesinkini görür ve iptal edebilir; bunları bütün hesaplar için kapatabilir de
(*Erişim token'ları* bölümünün sonundaki anahtar; `config.json`'da
`"personal_tokens_enabled": false`): o zaman hiçbir hesap token oluşturamaz, var olan
token'lar da yeniden açılana kadar 401 ile reddedilir (`personal access tokens are switched
off`), açık bir CAN akışınınki de; silinmezler, saklanırlar, bunlardan biriyle USB/IP
üzerinden ödünç alınmış bir CAN adaptörü de geri döner. Varsayılan açıktır; *REST API
token'ı* altındaki token'lar etkilenmez. Anahtarı tanımayan bir sürümde (3.3 ve öncesi)
hesapların token'ları yeniden çalışır, o sürüm `config.json`'u ilk kaydettiğinde de anahtarı
atar; yeniden yükseltildiğinde anahtar, bir admin onu tekrar kapatana kadar açık olur. Önceki
sürümü kendiliğinden geri getiren bir güncelleme (*geri alındı*, bkz.
[Güncellemeler](#güncellemeler)) için de bu geçerlidir: böyle bir güncellemeden sonra anahtara
bakın.

```bash
TOKEN="s2n_..."   # Ayarlar'dan üretilen token
# tüm eşlemeler (config + canlı durum)
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings
# eşleme oluştur
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"PLC-1","kind":"net","serial":{"port":"/dev/ttyUSB0","baudrate":9600},
       "network":{"mode":"server","bind_ip":"0.0.0.0","port":4001}}' \
  http://HOST:8080/api/v1/mappings
# yalnızca bazı alanları değiştir (JSON merge patch): burada TCP portu
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/merge-patch+json" \
  -d '{"network":{"port":4002}}' http://HOST:8080/api/v1/mappings/<id>
# başlat / durdur / yeniden başlat
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/stop
# trafiği 15 dakika kaydet, sonra trace dosyalarını listele ve indir
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"minutes":15}' http://HOST:8080/api/v1/mappings/<id>/capture
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/traces
curl -H "Authorization: Bearer $TOKEN" -O http://HOST:8080/api/v1/mappings/<id>/traces/<id>-capture.log
```
Uç noktalar: `GET/POST /mappings`, `GET/PUT/PATCH/DELETE /mappings/{id}`,
`POST /mappings/{id}/{start|stop|restart}`, `GET /mappings/{id}/default`,
`POST /mappings/{id}/{save-default|revert}`, `GET /live-changes`,
`POST /live-changes/{save-default|revert}`, `GET/DELETE /mappings/{id}/traces`,
`GET/DELETE /mappings/{id}/traces/{name}`, `POST/DELETE /mappings/{id}/capture`,
`POST /import`, `GET /status`, `GET /ports`,
`GET/PUT /pools` (port havuzları ve durumları; `PUT` hepsinin yerine geçer:
`{"pools": [{"name": "lab", "port": 3000}]}`, ayrıca `bind_ip`, `enabled`, `rotate`),
`GET /metrics`, `GET /info` (ser2netweb'in sürümü, API'nin sürümü ve sunduğu `features`),
`GET /health` ve `GET /openapi.json` (ikisi de kimlik doğrulamasız).
**Değişiklik geçmişi** (`features` içinde `change-history`,
[Değişiklik geçmişi](#değişiklik-geçmişi)): `GET /config/versions` (`?mapping=<id>` /
`?can_bus=<id>`: onu değiştiren sürümler) `{"versions": [{"id", "kind", "time",
"written_by", "current", "readable", "previous", "changes": {"mappings": [{"id", "name",
"change"}], "can_buses": [...], "settings": [...], "settings_hidden"}, "author": {"user",
"via", "time"}, "who": [{"time", "user", "action"}], "who_more"}]}` döner (`id`: `live`,
`default` ya da bir yedeğin dosya adı; `author` ve `who` operatör ve admin token'ları için:
`via` `web`, `rest`, `cluster`, `cli`, `signal`, `system` ya da `file`, admin token'ında
`ip` ve `what` (istek) ile; 3.6.0'dan önce yazılmış bir sürümde `author` `null`dır ve
`who` zamanına yakın denetim kayıtlarıdır, admin token'ında `detail` ve `ip` ile).
`GET /config/diff?from=<id>&to=<id>` (`to` verilmezse `live`; ayrıca `?mapping=` /
`?can_bus=`) `{"from", "to", "same", "mappings": [{"id", "name", "change", "fields":
[{"path", "from", "to", "secret"}]}], "can_buses": [...], "settings": [{"section",
"change", "fields"}], "settings_hidden"}` döner (dışarıda kalan bir değer: o sürümde böyle
bir ayar yok; gizli bilgi yalnızca `"********"`; `pools` dışındaki ayar bölümleri yalnızca
admin token'ına). `POST /config/restore`, `{"version": "<yedek>", "mapping": "<id>"}` (ya da
`"can_bus"`, admin token'ıyla) ile `{"kind", "id", "name", "version", "as_new", "changed",
"secrets_missing", "databases_left", "saved": false, "live_change"}` döner: canlı bir
değişiklik, bir düzenleme gibi denetlenir (`400`); bilinmeyen bir sürüm ya da sürümde
olmayan bir kimlik için `404`, okunamayan bir yedek için `409`. Gizli bilgiler, sürüm aynı
uç noktayı kullanıyorsa mevcut öğeninkiler olarak kalır; `secrets_missing`, sürümde ayarlı
olup şu an boş olan ve doldurulması gereken alanları sayar (bir `PATCH` ile): `{"field",
"reason": "none" | "endpoint", "differs": [...]}`; `transmit_off` bir CAN hattının
gönderiminden neyin kapalı geldiğini (`bus.listen_only`, `bus.loopback`,
`tx.periodic[<id>] (0x<tanımlayıcı>)`, `signals.autostart`, `tx.enabled`). `GET /config/versions`'ta
`"pending": true`, `changes`'i henüz hesaplanmamış bir sürümü işaretler (sonraki bir çağrı
onu getirir); `kept` ise bir adminin koruduğu sürümü (`features` içinde `config-keep`):
`null` ya da `{"note"}`, operatör ve admin token'larına `by` ve `time` ile.
`PUT /config/versions/<yedek>/keep`, `{"note": "..."}` ile (gövde isteğe bağlı; admin
token'ı, diğerlerine `403`) bir sürümü korur, korunan birinin notunu değiştirir; aynı yola
`DELETE` korumayı kaldırır. İkisi de `{"version", "kept", "changed", "kept_count",
"kept_max"}` döner (`changed`: o notla zaten korunuyorsa ya da korunmuyorsa `false`); tek
satırlık, en fazla 200 karakterlik bir metin olmayan not için `400`, yedek olmayan bir
kimlik için (`live` ve `default` da) `404`, zaten 10 sürüm korunuyorsa `409` `kept_limit`,
`backups/kept.json` okunamadığı sürece `409` `kept_unreadable` (o zaman
`GET /config/versions` `"kept_unreadable": true` döner ve hiçbir `kept` göstermez; hiçbir
şey budanmadığı için yedekler, dosya düzeltilene ya da kaldırılana kadar büyür).
Bir eşlemenin önyükleyicisi (API 1.12.0, `change-history-bootloader` özelliği): operatör ve
admin token'ları için bir eşlemenin kart ayarları ve varsayılan ortamı `/config/diff`'te onun
alanlarıdır (`bootloader.type`, `bootloader.options.…`, `bootloader.custom.…`,
`bootloader.credentials`, `bootloader.default.…` yolları); yalnızca önyükleyicisi değişen bir
eşleme `/config/versions`'ta `"only_bootloader": true` ile yer alır (`?mapping=` ile de);
izleyici token'ı ondan hiçbir şey almaz. `bootenv` ayar bölümü profilleri ve sıfırlama
kuyruğunu tutar. Bir eşlemenin `POST /config/restore`'u `"bootloader"` ekler: `restored`
(admin token'ı: kart ayarları ve varsayılan ortamı sürümdeki hâline döndü, hemen
`config.json`'a yazıldı; `changed` yalnızca eşlemenin kendi ayarlarını anlatır), `same`,
`left` (`"bootloader_left_reason"` ile: `admin_only` — bir adminin geri yüklemesi onu
değiştirecekken operatör token'ınınki onu bırakır — ya da `invalid`: sürümdeki şu an
kullanılamıyor) veya `none` (ne sürümde ne de şu an önyükleyici var); geçerli olduklarında da
`"bootloader_problem"` (sürümdeki kart ayarları bırakıldı: neden), `"bootloader_default_problem"`
(varsayılan ortamı bırakıldı: neden — kart ayarları ve varsayılan ortam her biri kendi başına
geri gelir), `"bootloader_secrets_missing"` (`["credentials.webhook_url", …]`: sürümde ayarlı,
şu an boş; asla ondan alınmaz), `"bootloader_reset_none": true` (webhook sıfırlaması *yok*
olarak geldi: şu an URL'i yok) ve `"bootloader_profile_missing"` (geri gelen varsayılan
ortamın artık olmayan profili: olduğu gibi tutulur).
```bash
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/config/versions
curl -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/config/diff?from=config-20261212T101500Z.json&mapping=<id>"
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"version": "config-20261212T101500Z.json", "mapping": "<id>"}' \
  http://HOST:8080/api/v1/config/restore
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"note": "firmware güncellemesinden önce"}' \
  http://HOST:8080/api/v1/config/versions/config-20261212T101500Z.json/keep
```
**CAN hatları** (`features` içinde `can`): `GET /can/adapters`, `GET/POST /can/buses` (bir
hattı oluşturmak, değiştirmek ve silmek admin token'ı ister), `GET/PUT/PATCH/DELETE
/can/buses/{id}`, `POST /can/buses/{id}/{start|stop|restart}`, `GET /can/buses/{id}/default`,
`POST /can/buses/{id}/{save-default|revert}`, `GET /can/buses/{id}/status`,
`.../ids`, `.../frames?after=SEQ&limit=N` (halka tampon), `POST .../send` (bir çerçeve ya da
bir liste, `{"id": "123", "data": "0102"}`; her çerçevenin sonucu, yankısı geldiğinde, en çok
bir saniye içinde), `GET/POST .../periodic`, `DELETE .../periodic/{job}`, `PUT .../settings`
(bit zamanlaması ve modlar hemen: hattın canlı bir değişikliği), `POST .../flush`, `POST .../busrestart`,
`POST/DELETE .../lock`. Canlı trafik `/api/v1/can/buses/{id}/stream` adresinde bir WebSocket'tir
(alt protokol `ser2netweb.can.v1`); aynı token ya da web arayüzündeki oturumla açılır. Bir
hattın USB adaptörünü ödünç verme (özel mod): `GET/POST/DELETE /can/buses/{id}/lend`
(`features` içinde `can-lend`); CAN rehberi: [`docs/CAN.md`](../CAN.md).
Bir hattın araçları (sayfasında her biri için bir sekme var): `GET .../diagnosis` (büyük
olasılıkla ters giden şey, en kötüsü önce, ne denenebileceğiyle) ve `GET /can/health` (bu
bilgisayarın CAN tarafı: çekirdek, modüller, USB adaptörler, yardımcı; başlangıçta log'a da
yazılır); hat gerektirmeyen bit zamanlaması hesaplayıcı
`GET /can/bittiming?controller=mcp2515&clock=8000000&bitrate=125000` (geçerli her ayar,
yazmaçlar, Linux'un seçeceği; Kvaser, STM32 bxCAN/FDCAN, FlexCAN, MCP2515, SJA1000, ESP32
TWAI) ve `GET /can/bittiming/registers?controller=bxcan&BTR=0x001E0003`; token'ın kullanıcısı
adına, hattın gönderme kurallarından geçerek çalışan işler: `POST .../jobs {"kind":
"canfdtest", "params": {...}}` (`canfdtest`, `sequence`, `id-sweep`, `generator`,
`timing-matrix`, `latency`, `expect`, `responder`, `bitrate-scan`; `GET .../jobs`
parametrelerini listeler), `GET .../jobs/{job}`, `DELETE` iptal eder,
`.../result?format=json|csv`; veritabanları: `PUT .../databases/{ad}` (gövde olarak bir DBC,
ARXML, KCD ya da SYM dosyası, en çok 16 MB, admin token'ı), `GET .../signals` (çözülen
değerler), `.../signals/history`, `.../signals/decode?id=123&data=0102`, `POST
.../signals/send {"message": "Engine", "values": {"Speed": 50}}` (`signals.e2e`'deki
sayaçlar ve sağlama toplamları doldurulur); rest-bus simülasyonu: `GET .../restbus`, `POST
.../restbus/start {"nodes": ["GW"]}`, `.../stop`, `PUT .../restbus/values {"message",
"signal", "value"}`; kayıtlar (`features` içinde `can-record`): `GET .../recordings`,
`GET/DELETE .../recordings/{ad}`, `GET .../ring?format=pcapng&last_s=60` (son çerçeveler
dosya olarak), `POST .../captures {"start": {"kind": "frame", "can_id": "1A5"}, "pre_s": 5,
"post_s": 10}`, `POST .../replays` (`{"file": ...}` ya da gövde olarak kayıt dosyası),
`/can/timelines` (operatör token'ları); canlı pcapng akışı: `GET .../pcap`; `POST
.../identify` adaptörün LED'ini yakıp söndürür. Bir hattın `alerts` ve `mqtt` bölümleri ayardır (`PATCH
/can/buses/{id}`); MQTT parolaları hiçbir yanıtta yer almaz (`********`), boş ya da maskeli
geri gönderilen parola kayıtlı olanı korur (`null` siler). Web arayüzünün kendi uç
noktaları (`/api/status`: panonun tablosu; `X-Content-Hash`'ini geri gönderen sayfaya `204`
ya da yalnızca değişen sayaçlarla yanıt verir) tarayıcı içindir: script'ler `/api/v1`
kullanır.

**Canlı ve varsayılan ayarlar** (`features` içinde `live-settings`, API 1.7.0): API'den
yapılan bir değişiklik, web arayüzündeki gibi canlıdır
([Canlı ve varsayılan ayarlar](#canlı-ve-varsayılan-ayarlar)): yanıtında `"saved": false`
vardır, yanıttaki her eşleme ve CAN hattının `live_change` alanı vardır (`null`,
`"changed"`, `"added"`) ve ser2netweb yeniden başlayınca varsayılan yine çalışır. **Eşlemeleri
ya da CAN hatlarını değiştiren bir betik, değişikliğin yeniden başlatmadan sonra da kalması
için onu varsayılan olarak kaydetmelidir:**
```bash
# varsayılanlardan farklı olan
curl -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/live-changes
# bir eşlemenin değişikliğini tut ya da varsayılanına döndür
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/save-default
curl -X POST -H "Authorization: Bearer $TOKEN" http://HOST:8080/api/v1/mappings/<id>/revert
# birkaçı birden (gövde yok: bütün canlı değişiklikler; CAN hatları admin token'ı ister)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"mappings": ["<id>", "<id2>"]}' http://HOST:8080/api/v1/live-changes/save-default
```
`GET /mappings/{id}/default` varsayılanı döndürür (yalnızca canlı olarak var olan bir eşleme
için `404`; gizli değerler viewer token'ına `GET`'teki gibi maskelenir). `POST
.../save-default` ve `.../revert` canlı silinmiş bir eşleme için de çalışır ve `{"id", "name",
"change", "saved", "live_change"}` döndürür (`change`: sahip olduğu canlı değişiklik,
`null`: yapılacak bir şey yoktu; `warnings`: geri getirilen ama başlamayan); `GET
/can/buses/{id}/default`, `POST .../save-default` ve `.../revert` bir CAN hattı için de aynı
(düzenlemeleri gibi admin token'ı). `POST /live-changes/save-default` ve
`/live-changes/revert` `{"mappings": [...], "can_buses": [...]}` alır (verilmeyen tür:
hiçbiri, `null`: hepsi, gövde yok: her şey; başka bir anahtar: `400`), ya hepsi ya hiçbiri;
CAN hatları işin içindeyse operator token'ı `403` alır ve onun çağrısı hiçbir CAN hattına
dokunmaz. Hatalar: ne canlı ne kayıtlı olan bir kimlik için `404`, sonuç
çağrının dışarıda bıraktığı başka bir eşlemenin ya da hattın hâliyle çakışacaksa `409`
(`conflict`; ayrıntı onun adını verir: onu da ya da hepsini alın), `config.json`
yazılamıyorsa `500`. `PATCH /mappings/{id}` de `If-Match` alır (eskiyse `412`). GET
/live-changes: `{"count", "mappings": [{"id", "name", "change"}], "can_buses": [...]}`,
canlı silinenler de (`"removed"`).

**`PUT` eşlemenin tamamını değiştirir.** Gövdenin içermediği her alan, yeni bir eşlemedeki
gibi varsayılanını alır: `0.0.0.0` üzerinde 4001 portunu dinler, istemci izin listesi yoktur,
salt okunur değildir, etkindir (durdurulmuş bir eşleme başlar), TLS, MQTT ve trace kapalıdır,
USB kimliği (`serial.match`) düşer ve `kind` `net` olur (seri↔seri köprü bir ağ dinleyicisine
dönüşür). Bu yüzden ya eşlemeyi `GET` ile alın, değiştirin ve tamamını `PUT` ile geri
gönderin, ya da **`PATCH`** kullanın: yalnızca gövdenin adını verdiği alanları değiştiren bir
RFC 7396 JSON merge patch. Bir nesne kayıtlı olanla birleşir (`{"network":{"port":4002}}` bind
adresini ve izin listesini korur), bir liste ya da değer eskisinin yerine geçer, `null` ise
alanı varsayılanına döndürür (`{"network":{"allowed_client_ips":null}}`). Sonuç her düzenleme
gibi denetlenir; reddedilen bir patch hiçbir şeyi değiştirmez (HTTP 400). Bir değişiklik
varsayılan olarak kaydedilene kadar canlıdır (aşağıda); varsayılan olarak kaydetme önceki
yapılandırmayı `backups/` içinde tutar.
**Trace dosyaları:** `GET /mappings/{id}/traces` bir eşlemenin trace dosyalarını listeler
(`name`, bayt olarak `size`, son yazılma zamanı Unix zamanı olarak `time`; ayrıca `tracing`,
şu an yazılan `file` ve `capture_until`). Listelemek ve bir dosyayı indirmek
(`GET .../traces/{name}`, denetim kaydına yazılır) **operator ya da admin token'ı** ister —
trace'ler cihaza gönderileni de içerir, viewer web arayüzünde de Dosyaya kayıt sekmesini görmez
(viewer token'ına `403`). `DELETE .../traces/{name}` tek dosyayı, `DELETE .../traces` hepsini
siler (açık bir trace yeni bir dosyada sürer). `{"minutes": n}` (1 - 1440) gövdeli
`POST /mappings/{id}/capture`, Dosyaya kayıt sekmesindeki gibi süreli bir kayıt başlatır; kayıt
sürerken yeniden gönderilirse yeni bitiş zamanı geçerli olur, `DELETE .../capture` kaydı
bitirir; `trace_both` ile zaten kaydedilen bir eşleme `409` yanıtı verir.
`options.trace_until` (kaydın bitiş zamanı) salt okunurdur: `PUT`, `PATCH` ya da
`POST /mappings` gövdesindeki değeri yok sayar (onu içermeyen bir `PUT` kaydı korur), içe
aktarmalar da öyle; bir eşlemenin kopyasında süreli kayıt olmaz.
`GET /mappings/{id}` eşlemenin revizyonunu `ETag` olarak verir: bunu bir `PUT`, `PATCH`
ya da `DELETE` ile `If-Match` olarak geri gönderirsen eşleme yalnızca o zamandan beri kimse
değiştirmediyse değişir (yoksa `412`, `precondition_failed`); `If-Match` olmadan eskisi gibi
çalışır.
Başlatma ve durdurma idempotenttir: ayarlarıyla zaten çalışan bir eşlemeyi başlatmak ya da
durmuş birini durdurmak hiçbir şeyi değiştirmez (`"changed": false`; istemcileri, seri portu
ve MQTT bağlantısı yerinde kalır). Çalışan bir eşlemeyi yeniden başlatmak için — örneğin
open string'ini yeniden göndermek için — `restart` kullan (aynı yollarda yenilenen bir TLS
sertifikasını `config.json`'un yeniden yüklenmesi de istemcileri düşürmeden okur).
Eşlemenin kendi ayarlarıyla gelen bir `PUT` ya da `PATCH` da hiçbir şeyi değiştirmez.
Bir değer metin olarak da gönderilebilir (`"9600"`; `"false"` false demektir); ayarın tipine
uymayan bir değer `400` ve ayarın yoluyla reddedilir (`serial.baudrate: "fast" is not a whole
number.`). Koruyucu bir ayar (`read_only`, `tls`) yalnızca JSON `true` / `false` alır: metin
reddedilir (`network.read_only: use true or false (JSON booleans), not a string.`), böyle bir
dosyanın içe aktarılması da. Elle düzenlenmiş bir `config.json`'da koruyucu bir ayardaki
(`read_only`, `tls`, `require_login`, `tls_verify`, `start_tls`, `mask_personal_data`,
MQTT'nin `tls_check_hostname`'i) metin,
2.9.0 öncesindeki gibi boş değilse onu açık tutar ve açılışta not düşülür. Yalnızca JSON `true` ile bir şeyi açan
ayarlar (`dual_stack`, `udp_broadcast`, `disconnect_without_device`, `open_on_connect`, `poll_with_clients`,
MQTT'nin `tx_enabled`'ı, `proxy_hsts`, `email_separately`) de metni
reddeder; elle düzenlenmiş bir `config.json`'da metin onları kapalı bırakır ve açılışta not
düşülür. Ayar olmayan anahtarlar yok sayılır ve yanıttaki `warnings` listesinde
adlandırılır. Beklenmeyen bir sunucu hatası da JSON bir `500`
döner.
Bir eşlemenin içerik kuralları `options.content_rules`'tır (`{"name", "match", "pattern",
"direction", "min_interval_s", "enabled", "disabled_reason"}` listesi; API özelliği
`content-alerts`; hiç yoksa
yanıtta yer almaz): kullanılamayan bir kural `400` ve nedeniyle reddedilir (`Content rule 1:
its search took longer than 100 ms on a test text, ...`), düzenli ifadesi uzun sürebilecek
bir kural bir `warnings` girdisiyle kabul edilir; bkz.
[Trafik içeriği uyarıları](#trafik-içeriği-uyarıları).
Kaydedilemeyen bir değişiklik hiçbir şeyi değiştirmez: yapılandırma doğrulanmıyorsa — örneğin
etkin başka bir eşlemeyle aynı seri portu, MQTT client ID'sini, Sparkplug B edge node'unu ya
da komut topic'ini kullanacak bir başlatmada — `400` (`validation`),
`config.json` yazılamıyorsa (dolu ya da salt okunur disk) `500` (`save_failed`) döner.
(Değişiklik artık canlı olduğundan bunu yalnızca varsayılan olarak kaydetme yazar.)
Durdurma her zaman durdurur.

**Tek değişiklikte çok sayıda eşleme:** `POST /import`, **Ayarlar → Eşlemeleri dışa / içe aktar**'ın
yazdığını ya da `GET /mappings`'in döndürdüğünü (`{"mappings": [...]}`), bütün bir
`config.json`'u (yalnızca eşlemeleri kullanılır) ya da klasik bir `ser2net.yaml` /
`ser2net.conf`'u alır. `?mode=merge` (varsayılan) aynı id'li, yoksa aynı adlı eşlemeyi
günceller (güncellenen bir eşleme gövdede olmayan ayarlarını korur), diğerlerini ekler;
`?mode=replace` mevcut eşlemelerin hepsini gövdedekilerle
değiştirir. Tek bir kayıttır — tek yedek, ya hep ya hiç: geçerli olmayan bir sonuç (aynı portta
iki eşleme gibi) bütünüyle reddedilir (HTTP 400) ve hiçbir şey değişmez. Bir dışa aktarmanın ya
da `config.json`'un CAN hatları (`can_buses`) aynı şekilde, yalnızca yönetici token'ıyla içe
aktarılır (başka bir token'ın içe aktarması onları bir uyarıyla dışarıda bırakır); onları
içermeyen bir gövde CAN hatlarını olduğu gibi bırakır. Gövdedeki eşlemelerin önyükleyicileri
de öyle (3.9.0, özellik `import-bootloader`: bir dışa aktarmanın ya da `config.json`'un
`bootenv`'i, içe aktarma formunun aldığı gibi alınır — bkz. [Yapılandırma & durum
dosyaları](#yapılandırma--durum-dosyaları) içinde *Önyükleyiciler eşlemeleriyle birlikte
taşınır*): başka bir token'ın içe aktarması onları bırakır (bir uyarı;
`bootloaders_left_out`) ve her eşlemenin satırında içe aktarmadan sonraki `bootloader`'ı
(`type`, `profile`, `from`: `file`, `kept`, `left` ya da `none`, `left_out`: gövdenin
kullanılamayan parçaları, `changed`, `secrets_missing`: doldurulacak gizli alanlar) ve `notes`
bulunur. `?dry_run=true` hiçbir
şeyi değiştirmeden ne olacağını döndürür: her eşleme eklenecek mi, güncellenecek mi, aynı mı
kalacak, kaldırılacak mı; sonuç reddedilecekse de nedeni:
```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  --data-binary @ser2netweb-mappings.json "http://HOST:8080/api/v1/import?mode=merge&dry_run=true"
```
**Token ile Prometheus:** `GET /api/v1/metrics`, `/metrics`'in (web arayüzü oturumu ister)
metriklerinin aynısını her API token'ına döndürür:
```yaml
scrape_configs:
  - job_name: ser2netweb
    metrics_path: /api/v1/metrics
    authorization:
      credentials_file: /etc/prometheus/ser2netweb-token   # token, örneğin bir viewer token'ı
    static_configs:
      - targets: ["HOST:8080"]
```
Token, üretilirken seçilen rolü taşır (*Yalnızca rolü değiştir* token'ı koruyarak rolü
değiştirir): `viewer` token'ı yalnızca okuyabilir (GET) ve kayıtlı
sırları (MQTT parolası ve istemci anahtarı parolası, bir eşlemenin TLS anahtar parolası)
`********` olarak maskeli görür;
bu maskeyi geri gönderen bir `PUT` ya da `PATCH` kayıtlı parolayı korur. `config.json`'daki `api_token_role` bir rol değilse `viewer` sayılır
ve açılış log'u bunu yazar.

**Her istemciye ayrı token:** **Ayarlar → REST API token'ı → Diğer token'lar**'da bir admin, bu
token'ın yanına adlı token'lar ekler; her birinin kendi rolü (`viewer` yalnızca okur,
`operator` değiştirebilir de) ve istenirse gün olarak bir bitiş süresi olur — örneğin
Prometheus ya da bir pano için salt okunur bir token, kurulum script'i için yazabilen bir
token; böylece her istemci eşlemeleri değiştirebilen bir token taşımaz. Denetim kaydı işlemi
yapan token'ı adıyla yazar (`api-token:AD`; ilk token `api-token` olarak kalır), birini iptal
etmek diğerlerini etkilemez, süresi dolan token HTTP 401
`{"error":"unauthorized","detail":"API token expired"}` alır ve Ayarlar her birinin en son ne
zaman kullanıldığını gösterir (ser2netweb açıldığından beri; diske yazılmaz). İlk token eskisi
gibi çalışır (`config.json`'da `api_token_hash` / `api_token_role`); adlı token'lar
`api_tokens`'ta tutulur, 2.8 ve öncesi bu anahtarı atar (ilk token'ları çalışmaya devam eder).
İki rol daha (3.5.0), başka bir düğümün *Filo güncellemeleri* sayfası için **kapsamdır**:
**Filo: izleme** yalnızca `GET /api/v1/info`, `/status`, `/health` ve `/updates`'e,
**Filo: izleme ve güncelleme** ayrıca `POST /api/v1/updates`, `/updates/install` ve
`/updates/approve`'a ulaşır (*Güncellemeler* altında *Filo güncellemeleri*); diğer her yol
onları reddeder. `scoped_api_tokens`'ta tutulurlar; 3.5.0 öncesi bir sürüm bu anahtarı atar:
orada çalışmaz olurlar. İki kapsam daha (3.6.0): **Geçmiş: okuma** (History: read)
yalnızca trafik geçmişinin okuma çağrılarına (aşağıda) ve `GET /api/v1/info`'ya ulaşır;
**Önyükleyici: uygula** (`bootenv-apply`) yalnızca [önyükleyici ortamı](#önyükleyici-ortamı)
çağrılarına (`/api/v1/bootenv/...`, `/api/v1/mappings/<id>/bootenv...`) ulaşır ve orada her
kipte bir yöneticinin yaptığı gibi uygular. 3.6.0 öncesi bir sürüm yalnızca bunlara sahip
bir token'ı yok sayar (orada çalışmaz olur; aşağıya bakın).

**Tek token'da birden çok kapsam** (3.6.0): **Kapsamlar (aşağıda işaretleyin)** rolü,
işaretlenen kapsamlarla tek bir token üretir — örneğin bu düğümün güncellemelerini ve
geçmişini gösteren başka bir düğüm için *Filo: izleme* ve *Geçmiş: okuma* —; token,
kapsamlarından herhangi birinin ulaştığı yere ulaşır, başka hiçbir yere ulaşmaz. Bir token'ın
kapsamları bir admin tarafından web arayüzünde yerinde değiştirilir (satırındaki
**Kapsamlar…**; bir adminin oturumunun betikleri için `PATCH /api/scoped-tokens/{id}`
`{"scopes": [...]}`, oturumun `X-CSRF-Token`'ıyla): onu kullanan her şey yeni token gerekmeden
çalışmaya devam eder, denetim kaydında `api_token_scopes` vardır. Kapsamlar kimlik bilgisidir,
bu yüzden **hiçbir API token'ı onları değiştiremez**, adminin token'ı da (`PATCH
/api/v1/scoped-tokens/{id}` `403` verir); bir adminin token'ı onları listeler (`GET
/api/v1/scoped-tokens`, token'ı ya da özetini asla vermez). `GET /api/v1/info` onları
`caller.scopes` içinde verir. `config.json`'da böyle bir token'ın `"scopes"` (hepsi) ve
`"scope"` alanı vardır; ikincisi 3.6.0 öncesi bir sürümün okuduğudur: token'ın en dar filo
kapsamı (*Filo: izleme ve güncelleme*'den önce *Filo: izleme*), yoksa 3.5'in bilmediği bir
kapsam. Böylece sürüm düşürüldüğünde filo kapsamı olan bir token orada tam o kapsamı tutar
(filo izlemesi sürer), olmayan orada yok sayılır — hiçbir zaman sahip olduğundan fazlasıyla
değil. Elle yapılan bir düzenleme `"scope"`'u `"scopes"`'tan daha azını söyler hale getirirse
token ikisinin de verdiğini tutar (açılışta bir not). Bu sürümün bilmediği bir kapsam (sonraki
bir sürümünki) bir notla dışarıda bırakılır; hiç kapsamı kalmayan token yok sayılır ve hiçbir
yere ulaşmaz.

**Trafik geçmişi** ([Trafik geçmişi](#trafik-geçmişi); API 1.10.0, özellik
`traffic-history`): `GET /history` her hattı listeler (`key`: `m-<eşleme kimliği>` ya da
`c-<hat kimliği>`, `label`, `kind`, `used`, `limit`, ns cinsinden `oldest` / `newest`,
`coverage_s`, `recording`, `paused`, `chain`, `deleted`); `GET /history/{key}` birini.
`GET /history/{key}/sessions?from&to&cursor&limit` oturumları en yeniden başlayarak sayfalar
(`next`: sonraki sayfanın imleci). `GET /history/{key}/events` olayları sayfalar (`from`,
`to`: RFC 3339 ya da epoch ns; `session`, `dir` (`to`, `from`, `A>B`, `B>A`), `type` (virgülle
ayrılmış kayıt türleri), `q` (metin), `qhex` (baytlar), `can_id` / `can_mask` (hex); `cursor`,
`limit` 1–5000 (500), `order` `asc` / `desc`; `text=1` bir eşlemenin baytlarını metin olarak,
`modbus=1` Modbus çerçevelerini ekler, Modbus ağ geçidinde varsayılan olarak açıktır); yanıtta
`events` (`no`: imleç; ns cinsinden `ts`; `type`; `sid`; bir veri kaydının `dir`, `len` ve
trafiği gören bir token için `hex`, `can_id`, `text`, `modbus`; bir JSON kaydının `attrs`; bir
viewer token `meta` almaz), `next`, `complete` (`false`: sınır, yaklaşık 8 MB yanıt, 3
saniyelik süre ya da aynı token'ın hattaki daha yeni bir sayfası yüzünden kesildi: `next` ile
devam edin), `full` (sayfa sınırında ya da boyutunda bitti), `cancelled` (daha yeni bir sayfa
onu bitirdi), `last` (bir canlı izlemenin `order=asc` ile devam ettiği yer) ve sayfanın
`sessions`'ı vardır. En yeni sayfa yazılmış olanı, en çok bir saniye eskisini gösterir. `GET /history/{key}/export?format=` text, csv, jsonl, pcapng, candump,
asc, trc, blf, raw, sessions-csv ya da sessions-json; aynı süzgeçler, `gzip=1`, `utc=1`,
`content=hex|text|both` (text) ve `modbus=1` ile dosyayı akış olarak verir (`api_history_export`
olarak denetim kaydına yazılır; `HEAD` yalnızca başlıkları verir ve denetim kaydına yazılmaz;
500 000 kayıttan fazla bir BLF için `400`, python-can yoksa BLF için `501`, ona yer yoksa
`507`). `from` ve `to` 1 ile 9999 yılları arasında bir zamandır (yoksa `400`). Okuyan her çağrı,
token aynı anda 2'sini (2 indirme) ya da herkes 8'ini (4; biri operatör ve admin token'larına
ayrılmış; bir viewer token'ın oturum listeleri: 1, tüm izleyiciler için 2) çalıştırırken `429`
verir: `Retry-After` sonra yeniden deneyin. İstemcisi bir dakika boyunca 1 KB/sn'den azını
alan bir indirme yarıda kesilir. `GET /history/{key}/verify`
özet zincirini denetler (`status`: verified, broken, empty; `broken_at`, `problem`).
`GET /history/settings` boyutları ve diski verir. Bir viewer token olayları trafiği olmadan
alır; trafikte arama ya da trafiği içeren bir indirme için `403` alır; operatör ve admin
token'ları ve Geçmiş: okuma hepsini alır. **Hiçbir token boyut değiştirmez ya da silmez**
(`PUT /history/settings`, `PUT /history/{key}/settings`, `DELETE /history/{key}` her token'a,
adminin token'ına da `403` verir): bunu bir admin web arayüzünde yapar.

**Arşiv hedefleri** ([Arşiv hedefleri](#arşiv-hedefleri); API 1.10.0, özellik
`history-archive`). Bir hedef geçmişi host'un dışına gönderir ve kimlik bilgileri tutar; bu
yüzden **hiçbir token bir hedefi değiştirmez, sınamaz ya da çalıştırmaz** (bir adminin kendi
erişim token'ı da): aşağıdaki üç `GET` dışındaki her çağrı her token'a `403` verir; bunları
bir admin web arayüzünde yapar, onun sayfası aynı çağrıları `/api/history/archive/...`
altında yapar (bir adminin oturumu, `X-CSRF-Token` başlığı) ve denetim kaydına yazılır.
`GET`'ler bir admin token'ı alır (admin rollü REST API token'ı, bir adminin kendi erişim
token'ı; operatör, viewer ve kapsamlı token'lar `403` alır): `GET /history/archive` hedefleri `status`'larıyla (`state`: idle, uploading, ok,
failing, host-key, unavailable, off; `last_ok`, `error`, `failures`, `next_try`, `next_due`,
`files`, `bytes`, `missed` ve `missed_acknowledged` (gönderilmeden silinen kayıtlar ve
onlardan bir adminin onayladıkları), `last_file`, hat başına `unsent`, `behind`, `lines`: her hatta
kaldığı yer `no` (son aldığı kayıt) ve dosya numarası `seq`), hangi türlerin olduğunu (ve
hangilerinin paketi eksik olduğunu), biçimleri, zamanlamaları ve şablon alanlarını listeler;
`GET /history/archive/{id}` bir hedefi; `GET /history/archive/preview?template=&line=&format=&gzip=`
bir dosyanın şu an alacağı adı verir. Bir hedefin yanıtında sırları, belirlenmişse `********`
olarak yer alır. Web arayüzünün çağrıları: `POST /history/archive` bir hedef ekler (`name`, `protocol`: folder, sftp, ftps, ftp, smb,
webdav, s3; `host`, `port`, `url`, `username`, `folder`, `bucket`, `region`, `s3_addressing`,
`ca_file`, `plain_trusted`, `credentials`: `password`, `ssh_key`, `ssh_key_passphrase`,
`secret_key`; `format`, `can_format`, `gzip`, `lines` (`[]`: her hat), `schedule`: hourly,
daily, segment; `template`, `backups`, `enabled`); `PUT` (verilen alanlar değişir; verilmeyen,
`""` ya da `********` olan bir sır korunur, `null` onu siler) ve
`DELETE /history/archive/{id}`; `POST /history/archive/{id}/test` (ya da henüz kaydedilmemiş bir hedefle
`POST /history/archive/test`; oradaki `id` kayıtlı bir hedefin sırlarını alır) bağlanır,
oturum açar ve klasörü denetler, hiçbir dosya yazmaz: `ok`, `detail` ve anahtarı onaylanan
anahtar olmayan bir SFTP sunucusu için `host_key`, `fingerprint`, `changed`;
`PUT /history/archive/{id}/host-key` `{"host_key": "ssh-ed25519 AAAA…"}` onu onaylar;
`POST /history/archive/{id}/upload` hemen bir tur başlatır (`202`);
`POST /history/archive/{id}/acknowledge` (gövde `{}` ya da `{"missed": N}`: gösterilen sayı,
ona kadar onaylanır) gönderilmeden silinen kayıtların uyarısını kaldırır (`acknowledged`:
kaç tanesi, ve `status`);
`PUT /history/archive/passphrase` `{"passphrase": "…"}` yedek parolasını belirler (`null`
kaldırır), parola hiçbir zaman yanıtlanmaz. Başarısız bir hattın kendi bekleme süresi
durumunda `line_next_try` olarak, okunamayan bir bloğun kayıtları `damaged` olarak bulunur.

**Diğer düğümlerin geçmişi** (özellik `history-fleet`; [Diğer düğümler ve Tüm
geçmiş](#diğer-düğümler-ve-tüm-geçmiş)): `GET /history/overview` her düğümü listeler
(`node`: bu düğümün ve bir cluster düğümünün düğüm kimliği, *Filo güncellemeleri*'ndeki uzak bir
düğüm için `fleet:<id>`; `name`, `kind` `self` / `peer` / `remote`, `status` `ok` / `old` /
`unreachable` / `forbidden` / `busy` / `error`, `detail`; diğer düğümlerin `addr`, `url`, `version` ve
`detail`'i yalnızca bir adminin token'ı için, diğerlerine boş) ve onun `lines`'ını (`GET
/history` gibi, artı `archived`: bir arşiv hedefine son yükleme, epoch saniye, ya da `null`);
`?nodes=local` yalnızca bu düğüm. `GET /history/search?address&user&kind&from&to&line&limit&nodes`
her düğümün hatlarının oturumlarında arar (yalnızca üst veri, en yeniden başlayarak; `nodes`:
`all`, `local` ya da düğüm kimlikleri; `truncated`: `limit`'ten (en çok 1000) fazlası
eşleşti; `complete: false` (en üstte ve o düğümün `nodes` girdisinde): bir düğümün araması 3
saniyelik süresinde durdu ya da orada çalışmadı — `status` `busy` (orada şimdi ona yer yok) ya da
`error` (yanıt yok); kullanıcı başına aynı anda bir arama). `GET /history/nodes/{node}`,
`/history/nodes/{node}/{key}` ve onun `/sessions`, `/events`, `/export`, `/verify` çağrıları,
başka bir düğümün hattı için bu düğüm üzerinden yukarıdaki çağrılardır: token'ın rolü burada
da geçerlidir (viewer token trafik almaz), o düğümün kuralları da orada. 3.6.0 öncesi bir
düğüm `501` `old_node` ("history needs 3.6 on <node>"), yanıt vermeyen bir düğüm `502`,
token'ında orada Geçmiş: okuma olmayan uzak bir düğüm `403`, bu düğümün alabileceğinden büyük
başka bir düğüm yanıtı `413` (daha az kayıt isteyin), bu düğüm üzerinden aynı anda 8'den
fazla ya da bir kullanıcının veya token'ın 3'ten fazla indirmesi `429` yanıtını verir.
`/export`'un bir `HEAD`'i orada bir `HEAD`'dir: başlıklar, hiçbir şey üretilmez, denetim kaydına
yazılmaz. Başka bir düğümün hatasının `detail`'i bir adminin token'ı için o düğümün kendi
metni, diğerleri için sade bir metindir ("<node> does not answer").

**Konsol komutları, diziler ve dosya aktarımları** (API 1.10.0, özellik `console-sequences`;
[kullanıcı tarafı](#konsol-komutları-ve-diziler)): operator ya da admin token'ı gerekir (viewer
token'ı okurken de 403 alır). `GET /api/v1/console/library?mapping=<kimlik>` ortak öğeleri, o
eşlemeninkileri ve — kişisel erişim token'ıyla — kendi öğelerini listeler;
`POST /console/library` bir öğe ekler (öğenin JSON'u ve `"level"`: `shared` admin token'ı
ister, `mapping` `"mapping"` ile, `personal` kişisel erişim token'ı), `PUT` / `DELETE
/console/library/<öğe kimliği>` değiştirir ya da siler. `POST /console/preview` adımları
değerler yerleştirilmiş olarak yanıtlar. `POST /console/run` bir kütüphane öğesini (`"item"`)
ya da bütün olarak verileni (`"sequence"`, `"command"`) bir eşlemede (`"mapping"`, `"params"`)
ya da birçoğunda (`"targets": [{"mapping", "params"}]` ya da `"csv"`) çalıştırır ve işi (ya da
toplu çalıştırmayı ve işlerini) 202 ile yanıtlar; tekrarlanan bir komut `"repeat_for_s"`
(varsayılan 3600, en fazla 86400) ve `"repeat_count"` alır (`progress.ends_at` ne zaman
biteceğini söyler). `?wait=N` (en fazla **60** saniye: nginx gibi
ters vekiller bir isteği varsayılan olarak 60 sn sonra keser) iş bitince 200, N saniye sonra
hâlâ sürüyorsa 202 ile yanıtlar; daha uzun bir iş `GET /console/jobs/<iş kimliği>` ile
izlenir (orada da `?wait=`; `?transcript=N` dökümünün son N girdisini ekler), dökümü
`GET /console/jobs/<iş kimliği>/transcript` (metin dosyası), `POST /console/jobs/<iş
kimliği>/stop` onu durdurur, `GET /console/bulks/<kimlik>` ve `POST /console/bulks/<kimlik>/stop`
toplu çalıştırma için aynısını yapar. `GET /console/mappings/<kimlik>/writers` orada iş
çalışıp çalışamayacağını, şu an başka kimin yazdığını ve portu hangi işin tuttuğunu söyler.
Ret: 409 `unsupported` (`reason`: `kind`, `modbus`, `read_only`, `stopped`) ya da `busy`
(`job`: portu tutan işin kimliği), 400 `validation` (`path`: yanlış olan kısım; toplu
çalıştırmada `rows`), 429 `limit`.
```bash
# kayıtlı bir diziyi değerleriyle çalıştır, sonucu 60 sn'ye kadar bekle
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<öğe kimliği>","mapping":"<kimlik>","params":{"ipaddr":"10.0.0.7"}}' \
  "http://HOST:8080/api/v1/console/run?wait=60"
# aynısını iki kartta birden, her birini kendi adresiyle
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<öğe kimliği>","csv":"mapping,ipaddr\nkart-1,10.0.0.11\nkart-2,10.0.0.12"}' \
  http://HOST:8080/api/v1/console/run
# YMODEM ile dosya gönder (önce cihazda loady'yi başlat), sonra izle
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
  --data-binary @u-boot.itb \
  "http://HOST:8080/api/v1/console/transfers?mapping=<kimlik>&protocol=ymodem&name=u-boot.itb"
curl -H "Authorization: Bearer $TOKEN" "http://HOST:8080/api/v1/console/transfers/<iş kimliği>?wait=30"
```
`POST /console/transfers` `protocol` olarak `xmodem`, `xmodem-1k` ya da `ymodem` ve gövde
olarak dosyayı (ya da `file` parçalı bir multipart form: YMODEM için birden çok) alır, en
fazla 64 MB; `POST /console/transfers/<iş kimliği>/cancel` onu iptal eder.

**Önyükleyici ortamı** (API 1.10.0, özellik `bootloader-env` — bir **önizleme**: `GET
/info` onu `"preview"` altında da listeler; [kullanıcı tarafı](#önyükleyici-ortamı)): operatör ya da yönetici token'ları veya
`bootenv-apply` kapsamlı bir token. Profiller: `GET/POST /bootenv/profiles`,
`GET/PUT/DELETE /bootenv/profiles/<ad>` (gizli alanlar REDACTED; REDACTED gönderen bir `PUT`
onları korur; `POST`'ta `"text"` ya da `"from_snapshot"`; yöneticiler). Bir kart: `GET
/mappings/<id>/bootenv` (ya da `POST .../bootenv/pull`) onu bir anlık görüntüye okur,
`GET/PUT/DELETE /mappings/<id>/bootenv/<ad>` (ya da `.../bootenv/vars/<ad>`; katı bir ad
olmayan ad 400 alır; sayfalar `POST .../vars/<ad>/read` ile okur) tek bir değişken,
`POST /mappings/<id>/bootenv/apply` bir profil (`{"profile", "values", "mode":
merge | exact | factory, "method": auto | A | B | C, "verify": "reboot", "save": false,
"reset": true | false, "reset_first": true, "ack_unsaved": true, "new_board": true
(yöneticiler), "force": true, "ram_addr", "expect": {"serial#": ...}}`; bir sıfırlama
eşlemenin kart ayarlarında ayarlanmış birini ister ve bilinmeyen bir `saveenv`'den sonra
`ack_unsaved` olmadan yapılmaz), bir metin —
`file` ve aynı alanlarla multipart bir form, alanları sorguda olan bir `text/plain` gövde
ya da JSON'da `"text"` — parametresiz, tam olarak olduğu gibi yazılır (`"profile"` bu durumda yalnızca profile ait
seçenekleri — yöntem, korunan değişkenler, … — kullanılan profili adlandırır, `"save_as_profile"` onu saklar) — ya da ikisi de yoksa
eşlemenin varsayılan ortamı; `POST .../bootenv/factory` bir fabrika sıfırlaması.
`GET/PUT/DELETE /mappings/<id>/bootenv/default` varsayılan ortam (`GET`'te son anlık
görüntüyle farkı, `dirty` ve `power_on_pending` — iki adımlı bir sıfırlamanın henüz
yanıtlanmamış güç açma isteği; kart ayarları kalır); `GET/PUT /mappings/<id>/bootloader`
(API 1.11.0, özellik `bootloader-board`) eşlemenin kartı — önyükleyicisinin türü (`type`: `none`,
`uboot` ya da `custom`) ve üzerindeki her işin kullandığı bağlantı ayarları: `options`
(komut istemi, duraklamalar, `autoboot`, `reset`, `linux`, …), `custom` şablonları ve
`credentials` (REDACTED; REDACTED göndermek korur, `""` siler); `PUT` bir yöneticinin, verilmeyen
bir anahtar varsayılanını alır; `GET` onun `rev`'ini verir ve onu geri gönderen bir `PUT`
(isteğe bağlı), kart o zamandan beri değiştiyse 409 `changed` ile (güncel `rev`'le) reddedilir.
Türü `none` olan bir eşlemedeki her iş 409 `no_bootloader`
alır; kartın türünden başka türde bir profil 400 (yol `profile`). `GET /bootenv/rows` her eşlemenin `{"type", "status",
"dirty"}` bilgisini bir kerede verir (`status`: `same` ya da `differs` — en yeni anlık
görüntünün varsayılan ortamla karşılaştırması —, `unread`, `no_default`, `problem` —
varsayılan kullanılamıyor, anlık görüntüden önce de —, türü `none` olana `""`); `GET /bootenv/mappings` ve `/bootenv/defaults` eşleme başına
`"bootloader": {"type", "status"}` içerir; bir profilin `legacy_board` alanı onun 3.7'nin kart
ayarlarını hâlâ taşıdığını söyler (saklanır, kullanılmaz); `GET/PUT /bootenv/settings` PDU başına sıfırlama kuyruğu
(`{"reset_queue": {"in_flight", "gap_s", "wait_max_s"}}`; `PUT` bir yöneticinin; `GET`
saklanan güç açma isteklerini — PDU'nun adresi yalnızca yöneticilere —,
`power_store_unreadable` alanını ve yöneticiler için hedef başına süren istekleri de verir);
`POST` / `DELETE /mappings/<id>/bootenv/power-on` (bir yönetici; silinmiş bir eşlemenin
kimliği de) saklanan bir güç açma isteğini hemen yeniden gönderir (sabitlenmiş istek;
`{"use_current": true}`: onun yerine kart ayarlarının şimdiki isteği) ya da kartın gücünü
denetledikten sonra iptal eder (`?token=` gösterildiği gibi) — sıfırlamanın kendi işi onu
hâlâ gönderirken 409; `DELETE /bootenv/power-on/unreadable` (bir yönetici) ayrıştırılamayan
güç açma kaydını onaylar; `DELETE /mappings/<id>/bootenv/dirty` (bir yönetici) kart
sıfırlandıktan sonra kaydedilmemiş değişiklik işaretini kaldırır. Anlık görüntüler: `GET /bootenv/snapshots[?mapping=]`, `GET/DELETE
/bootenv/snapshots/<id>`; `POST /bootenv/diff` iki tarafı karşılaştırır (`{"snapshot"}`,
`{"latest": eşleme}`, `{"profile"}`, `{"default": eşleme}`, `{"vars"}`, `{"text"}`). Birçok
kart: `POST /bootenv/apply-bulk` (`targets`, `mappings` ya da `mapping` veya `serial#` ile
anahtarlanan bir `csv`). Karta yönelik her işlem `202 {"job", "status_url", "status"}` ile
yanıt verir (`?wait=N` ile iş bittiyse 200, en çok 60 sn); `GET /bootenv/jobs/<id>` adımları
ve `result.bootenv`'i (yöntem, plan, yoklama, önceki ve sonraki anlık görüntüler, geri
okumanın farklarıyla `verify`, `persistent`, uyarılar) verir; `.../transcript` ve
`.../stop` konsol işlerindeki gibidir.
```bash
# hazırlık: bootenv-apply kapsamlı bir token ile bir metni tam kipte uygula
curl -X POST -H "Authorization: Bearer $TOKEN" -F file=@env.txt -F mode=exact \
  -F 'values={"serial":"A1234"}' "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
# bir kartı varsayılan ortamına döndür (operatör token'ı)
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
```

---

## Güvenlik

Arayüz **varsayılan olarak parola korumalı**. Varsayılan bind **127.0.0.1**; ağa açmak
için açılışta IP seçimi gerekir ve TLS'siz ağ bind'inde uyarı verilir. LAN'a açılan
kurulumlarda TLS (`admin_ui.tls_*`) ve eşleme bazlı `allowed_client_ips` önerilir.
Raw TCP düz-metindir — güvensiz ağlarda dikkat. Allowed/priority listesinde tek başına
`0.0.0.0`/`::` "herkes" demektir, IPv4 ve IPv6 istemciler birlikte; `0.0.0.0/0` tüm IPv4,
`::/0` tüm IPv6 istemciler demektir. IPv4-mapped bir girdi (`::ffff:192.168.1.0/120`)
eşlediği IPv4 adreslerine uyar. IP adresi ya da ağ olmayan bir girdi (bir host adı, bir
aralık, virgülle birleştirilmiş bir liste — yalnızca elle düzenlenmiş bir `config.json`'da
olabilir, her düzenleme onu reddeder) dışarıda bırakılır; açılış log'u, eşlemenin başlangıcı
ve düzenleme formu bunu söyler. Hiçbir girdisi kullanılamayan bir izin listesi her istemciyi
reddeder (2.9.0'dan önce herkesi kabul ediyordu). Bir eşlemenin seri portu yalnızca cihaz
yolu ya da COM
adı olabilir; pyserial URL işleyicileri (`socket://`, `rfc2217://`, `spy://`, `loop://`, ...)
port olarak kabul edilmez.

**Eşleme başına TLS:** TLS'li bir dinleyici (TCP sunucu, Modbus gateway) kendi sertifikasını
ve anahtarını sunar; **İstemci CA sertifika dosyası** (`network.tls_client_ca`) verilirse
yalnızca sertifikası bu dosyadaki bir sertifikaya zincirlenen istemcileri alır (stunnel
`verify` ya da Modbus/TCP Security istemcilerinin beklediği karşılıklı TLS) ve her istemcinin
sertifika konusunu loglar; izin listesi yine önce denetlenir. Dışarı bağlanan bir eşleme her
bağlantıda sunucu sertifikasının SHA-256 parmak izini loglar ve onu bir **CA sertifika
dosyasıyla** (`network.tls_ca`: sertifika ona zincirlenmeli ve uzak sunucunun adını
taşımalı) ve/veya bir **sunucu sertifikası parmak iziyle** (`network.tls_fingerprint`;
sertifika değişmeden önce yenisini de listeye ekleyin) denetler; sertifikası ve anahtarı
isteğe bağlıdır ve istemci sertifikası isteyen bir sunucuya sunulur. **CA dosyası ya da
parmak izi olmadan dışarı bağlanan TLS yalnızca şifreler:** ağ yolundaki herkes kendini
sunucu gibi gösterebilir. CA dosyası PEM (bir ya da daha çok sertifika) ya da DER olabilir
ve içindeki her sertifikaya güvenilir, kendinden imzalı bir sunucunun kendi sertifikası da.
Şifreli bir anahtar parolasını ister (**TLS anahtar parolası**, `network.tls_key_password`;
yönetim arayüzü için Ayarlar → *Yönetim arayüzü için TLS (HTTPS)* altında *Anahtar
parolası*, `admin_ui.tls_key_password`): ser2netweb
konsolda asla parola sormaz; parola yoksa eşleme, yönetim arayüzünün anahtarındaysa açılış,
bunu söyleyen bir hatayla durur. Form ve REST API bir eşlemenin dosyalarını kaydederken
yükler ve yönetim arayüzünün kendi anahtarını reddeder; form kayıtlı anahtar parolasını hiç
göstermez, REST API de viewer token'ına maskeli verir.
**Dosyaları tarayıcıdan yükleme** (admin): dosyaları sunucuya kopyalamak yerine, Ayarlar →
*Yönetim arayüzü için TLS (HTTPS)* altındaki *Bu bilgisayardan sertifika ve anahtar yükle…*
yönetim arayüzünün sertifika ve anahtarını alır, ayarlar ve yeni bağlantılara hemen sunar;
bir eşlemenin formundaki *Bu bilgisayardan TLS dosyaları yükle…* ise bir sertifikayı
anahtarıyla ve/veya yanında durduğu alanın CA dosyasını alır ve yollarını formun alanlarına
yazar (form uygulanınca geçerli olurlar). Her biri en fazla 256 KB olan PEM dosyaları (CA
dosyası DER de olabilir). Saklanmadan önce ser2netweb'in yükleyeceği gibi yüklenirler:
sertifikaya ait olmayan bir anahtar, parolası verilmemiş şifreli bir anahtar ya da
sertifika içermeyen bir CA dosyası reddedilir; yönetim arayüzünün anahtarı bir eşleme için
(ya da bir eşlemeninki yönetim arayüzü için) de reddedilir, başka biçimde yazılmış bir
kopyası ya da başka bir sertifikayla da (açık anahtarlar karşılaştırılır). Dosyalar veri
klasörünün `tls/` dizininde `uploaded-<hash>-cert.pem` / `-key.pem` / `-ca.pem` adlarıyla,
her biri kendi özetiyle adlandırılarak (bir yükleme kullanılan bir anahtarın yerine geçmez),
yalnızca ser2netweb'in çalıştığı hesabın okuyabileceği şekilde saklanır ve her yükleme
denetim kaydına yazılır (`admin_tls_upload`, `tls_upload`). Daha önce yüklenen dosyalar siz
silene kadar orada kalır (bir yapılandırma yedeği onları hâlâ gösteriyor olabilir); sunucuda
zaten bulunan dosyalar için yol alanları eskisi gibi çalışır. Sertifika yönetilemeyen yerlerde güvenilmeyen
ağın önünde bir VPN (WireGuard) ya da stunnel seçenektir.

**HSTS:** admin TLS açıkken sayfalar ve REST API yanıtları bir yıllık `max-age` ile
`Strict-Transport-Security` taşır. Sertifikaya güvenen ve arayüze host adıyla (IP adresiyle
değil, sertifika uyarısı geçilerek de değil) gelen bir tarayıcı, her ziyaretten sonra bu süre
boyunca o ad için her portta yalnızca https:// kullanır: aynı addaki düz HTTP ya da
self-signed başka web arayüzleri o tarayıcıda açılmaz, TLS kapatılınca bu arayüz de.
**Ayarlar → Yönetim arayüzü için TLS (HTTPS) → HSTS max-age (saniye)** (`admin_ui.hsts_max_age`, 0 ile 63072000 saniye
arası) bunu hemen değiştirir; 0, tarayıcıların bunu unutmasını sağlayan `max-age=0`
gönderir. TLS'yi kapatmadan önce 0 yapın ve kullanıcıların arayüzü bir kez açmasını bekleyin.

**Yönetim arayüzünün sertifikası:** Ayarlar → *Yönetim arayüzü için TLS (HTTPS)* ayarlı
sertifikanın adını, diğer adlarını ve geçerlilik aralığını (UTC) gösterir; süresi dolmuşsa,
henüz geçerli değilse ya da 30 gün içinde bitecekse işaretler. Açılış log'u da aynı satırı
yazar (bu durumlarda WARNING olarak); self-signed ve bir CA'nın verdiği sertifika için aynı
şekilde. *Self-signed sertifika üret* toplam 825 gün geçerli, şu andan bir gün öncesinden
başlayan bir sertifika üretir; böylece saati biraz geride olan istemciler onu hemen kabul
eder (`cryptography` paketi olmayan bir kaynak kurulumu `openssl` komutunu kullanır, onun
sertifikası şu andan başlar). Tarihleri sunucunun saatinden alınır: saat yanlışken üretilen
bir sertifika, saati doğru olan istemcilere süresi dolmuş ya da henüz geçerli değil görünür;
bu yüzden saat olabileceğinden erkeni gösteriyorsa sayfa uyarır (bkz. *Saat
senkronizasyonu*).

**Bağlantı sınırları:** TLS'li bir eşlemede `allowed_client_ips` listesinde olmayan bir host,
TLS el sıkışmasından önce kapatılır; el sıkışma 15 sn içinde bitmelidir ve bir adresten aynı
anda en fazla 32 (toplamda 128) el sıkışma yürür. Fazlası, bunlardan birinin bitmesini 15 sn'ye
kadar bekler (bir adresten en fazla 64, toplamda 256 bağlantı); böylece bir istemcinin toplu
yeniden bağlanması reddedilmez, sırayla karşılanır. Kapasite, `kick_old_user` ve "Busy"
satırı yine el sıkışmadan sonra gelir. Yönetim arayüzü, bağlandıktan ya da son yanıttan sonra
`admin_ui.request_timeout_s` (10 sn) içinde tam bir istek başlığı göndermeyen, ardından
istek gövdesi gelmeyi kesen (gövdeye bu süre artı gelen her KiB için bir saniye tanınır) ya
da bir yanıttan bu süre boyunca hiçbir şey almayan bağlantıyı kapatır (konsol WebSocket'i
süreye tabi değildir) ve aynı anda en fazla `admin_ui.max_connections`
(256), bir adresten en fazla `admin_ui.max_connections_per_ip` (64) bağlantı kabul eder;
TLS el sıkışması bir eşleminkiyle aynı sınırlara tabidir. Bu adres başına sınırlarda bir
IPv6 istemci /64 ağıyla sayılır (bir makine /64'ünün her adresini kullanabilir). Bu
anahtarlar yalnızca `config.json`'dadır (0 = sınır yok); bir reverse proxy arkasında tüm
kullanıcılar proxy'nin adresinden gelir, gerekirse adres başına sınırı yükseltin. Süreç açık dosya sınırına
yaklaşınca yeni bağlantılar (her eşlemeye ve arayüze) log'a bir satır yazılarak reddedilir;
böylece seri portlar, log'lar ve yapılandırma ihtiyaç duydukları dosyaları açabilir.

**UDP eşlemeleri:** `allowed_client_ips` her datagram için denetlenir, ama baktığı şey
datagram'ın kaynak adresidir ve ağdaki bir gönderici bu adresi taklit edebilir; yani UDP'de
izin listesi kimlik doğrulama değildir. Yanıt adresi yoksa izinli her gönderici (ya da izinli
bir adresi taklit eden biri) tek bir datagram'la cihazın çıktısını devralır, salt okunur
eşlemede bile; göndericinin her değişimi loga yazılır (en fazla dakikada bir). Çıktıyı doğru
makinede tutmak için bir **yanıt adresi** girin. Güvenilmeyen ağlarda TLS'li bir TCP eşlemesi
ya da bir güvenlik duvarı kullanın.

**MQTT komutları (Modbus edge modu):** yazılabilir noktalar, broker'ın `<topic>/<nokta>/set`
topic'ine ya da Sparkplug B'de `spBv1.0/<group>/NCMD/<node>` ve
`spBv1.0/<group>/DCMD/<node>/<cihaz>` topic'lerine yayın yapmasına izin verdiği her
istemciden değer alır. ser2netweb bu istemcilerin kimliğini kendisi doğrulamaz ve
`allowed_client_ips` yalnızca Modbus/TCP portunu kapsar; asıl yetkilendirme broker'ın erişim
kurallarıdır (ACL): komut topic'lerine yalnızca çıkışları anahtarlaması gereken istemciler
yayın yapabilsin, broker'a TLS ve kullanıcı adı/parola ile bağlanın. **Salt okunur** her
yazmayı reddeder. MQTT'den yazma alan eşlemeler panoda **CMD**, broker bağlantısında TLS ya
da kullanıcı adı yoksa **CMD ⚠** etiketiyle gösterilir (ayrıca açılışta loga uyarı düşer).
`<topic>/tx`'i cihaza yazan bir seri eşleme için de aynısı geçerlidir (o da **CMD**).
Örneğin `plant/line3` ana topic'i için bir Mosquitto `acl_file`:
```
user ser2netweb
topic readwrite plant/line3/#
user scada
topic write plant/line3/+/set
topic read plant/line3/#
user historian
topic read plant/line3/#
```

**Açık erişim (isteğe bağlı):** yalnızca güvenilir ağlar için, bir admin
**Ayarlar → Web arayüzü erişimi**'nden *Web arayüzü için giriş (parola) zorunlu olsun* işaretini kaldırıp ziyaretçilere bir rol
(`viewer` salt-okunur / `operator` / `admin`) verebilir. Oturum açmak yine mümkündür
(kendi rolünüz geçerli olur), RBAC ve CSRF aynen uygulanır, **REST API her zaman
token ister**. Açık erişim yalnızca arayüze **IP adresi, `localhost` veya makinenin
kendi adıyla** gelindiğinde geçerlidir — başka bir alan adıyla (ör. DNS-rebinding yapan
kötü niyetli bir sayfa) gelen istekler giriş ekranına yönlendirilir. Ters proxy arkasında
proxy özgün adı `X-Forwarded-Host` ile iletmelidir (iletmiyorsa girişi açık tutun).
LAN cluster'daki **diğer düğümler** yalnızca oturum açınca görünür ve yönetilebilir;
erişim kapatılınca/rol değişince açık konsollar da kapanır. Açıkken arayüzde uyarı
gösterilir ve açılışta loga yazılır.

**Giriş bilgilendirmesi (isteğe bağlı):** **Ayarlar → Web arayüzü erişimi → Giriş
bilgilendirmesi**, giriş ve ilk kurulum sayfalarının giriş yapılmadan önce göstereceği bir
metin belirler — bir aydınlatma metni ya da IEC 62443 (SR 1.12) ve NIST SP 800-53'ün (AC-8)
istediği sistem kullanım uyarısı — ve metnin tamamına isteğe bağlı bir http(s) bağlantısı.
Düz metindir (satır sonları korunur, en fazla 2000 karakter, HTML olmaz;
`admin_ui.login_notice`, `admin_ui.login_notice_url`); açık erişimde giriş yapmayan
ziyaretçiler onu üst bardaki *Bilgilendirme* bağlantısında bulur. Değişiklikler denetim
kaydına yazılır (`login_notice_set`). Varsayılan olarak hiçbiri yoktur.

**Başka sitelerden gelen istekler:** tarayıcı bir değişikliği (web arayüzüne giden her
POST, PUT, PATCH ya da DELETE) başka bir sitenin sayfasının gönderdiğini söylüyorsa istek
403 ile reddedilir: `Sec-Fetch-Site` `same-origin` (ya da adres çubuğuna yazılınca gelen
`none`) değilse ya da `Origin` arayüze gelinen
adres değilse — aynı host'un başka bir portu ve kardeş bir alt alan adı da başka site
sayılır. Bu, CSRF token'ına ek bir kontroldür; token her giriş ve çıkıştan sonra yenilenir
ve oturum kadar geçerli kalır. Ters proxy arkasında proxy, tarayıcının kullandığı adresi
port dahil `Host` ya da `X-Forwarded-Host` olarak iletmeli ya da bu adres genel URL olmalıdır
(Ayarlar → Reverse proxy); all.log reddedilen `Origin`'i ve arayüzün gördüğü adresi yazar.
`Origin` başlığı göndermeyen betikler, REST API ve cluster eşleri bundan etkilenmez.

**Ters proxy arkasında:** konsol ve hex görünümü WebSocket'leri de aynı şekilde denetlenir:
tarayıcının el sıkışması, bu arayüzün kendi sayfasından geldiğini söylüyorsa
(`Sec-Fetch-Site: same-origin`, HTTPS'te gönderilir) ya da `Origin`'i port dahil `Host`,
`X-Forwarded-Host` veya `Forwarded: host=` içindeki adresse ya da genel URL ise kabul edilir.
Bu yüzden proxy tarayıcının adresini iletmeli — nginx'te `proxy_set_header Host $http_host;`,
Apache'de `ProxyPreserveHost On`, IIS ARR'de `preserveHostHeader` (Caddy ve Traefik bunu zaten
yapar) — ve WebSocket yükseltmesini geçirmelidir; düz HTTP'de (`localhost` dışında)
tarayıcılar `Sec-Fetch-Site` göndermediği için orada yalnızca adres belirleyicidir. all.log reddedilen `Origin`'i ve
arayüzün gördüğü adresleri dakikada en fazla bir kez yazar. Gerisi **Ayarlar → Reverse
proxy**'de: **genel URL** (kullanıcıların açtığı adres; origin'i arayüzün kendi adresi
sayılır, boş bir SSO redirect URI'si ondan oluşturulur, bildirimler ona bağlantı verir ve
içindeki bir yol — `https://gw.example.com/ser2netweb` — arayüzü o yolun altında da sunar,
oradaki cookie'ler ayrıdır; `/` doğrudan erişimde çalışmaya devam eder), **güvenilen
proxy'ler** (`X-Forwarded-For` ve `X-Forwarded-Proto` yalnızca onlardan gelince dikkate
alınır — varsayılan olarak hiçbiri; 2.8.1'e kadar `127.0.0.1` / `::1`'den gelen her bağlantıya
güveniliyordu) ve proxy üzerinden HSTS (varsayılan kapalı). Tarayıcı HTTPS kullandığında
cookie'ler Secure olur; `X-Forwarded-Proto: https` gönderen bir TLS proxy arkasında da.
`SER2NETWEB_PUBLIC_URL` / `SER2NETWEB_TRUSTED_PROXIES` bunları bir çalıştırma için ayarlar;
`FORWARDED_ALLOW_IPS` çalışmaya devam eder. nginx, Apache, Caddy, Traefik ve IIS örnekleri ve
bir şey eksik olduğunda all.log'un ne yazdığı (İngilizce):
[docs/REVERSE-PROXY.md](../REVERSE-PROXY.md).

**Parolalar:** yerel hesapların parolaları scrypt hash'i olarak saklanır (N=2^14, r=8, p=5,
OWASP'ın en düşük önerisi; hash maliyetini kendisi taşır, böylece maliyet ileride
artırılabilir). 2.8.1 ya da daha eski bir sürümün yaptığı hash çalışmaya devam eder ve o
hesabın bir sonraki girişinde bugünkü maliyetle yenilenir (oturumları sürer; `config.json`
kaydedilir ve her kayıtta olduğu gibi `backups/`'ta tutulur). Parolalar Unicode NFKC olarak karşılaştırılır:
aksanı tek karakter ya da iki karakter olan bir harf (macOS'tan ya da bir PDF'ten
yapıştırılan metin), bölünmez boşlukla normal boşluk, tam genişlikli karakterler aynı
parolayı verir. Dizine (LDAP) parola yazıldığı gibi gider. **2.8.1'e ya da daha eski bir
sürüme dönerken:** o sürümler 2.9'un yaptığı hash'leri okuyamaz, yani 2.9 altında giriş
yapmış ya da parolası belirlenmiş bir hesap orada giriş yapamaz: `ser2netweb --set-password AD` ile (2.8.1) yeni parola verin; böyle
bir komutu olmayan 2.8.0 ve öncesinde `backups/` içinden yükseltmeden önceki bir
`config.json`'u geri koyun.

**Oturumlar:** oturum olmadan açılan bir sayfa giriş sayfasına, girişten sonra da o sayfaya
geri gider (`/login?next=<sayfa>`); `/metrics` bunu bir tarayıcı için yapar, bir scraper'a
`401` döner. Çıkış yapınca o oturum sunucuda da biter (çerezin bir kopyası da artık
çalışmaz). **Ayarlar → Kullanıcılar**'da admin bir kullanıcının tüm oturumlarını kapatabilir
ya da yerel bir kullanıcıya yeni parola verebilir (bu da oturumlarını kapatır); herkes
*Diğer oturumlarımı kapat* ile kendi diğer oturumlarını kapatabilir. **Ayarlar → Web arayüzü
erişimi → Herkesin oturumunu kapat** yeni bir oturum anahtarı üretip tüm oturumları bir anda
kapatır (düğmeye basan admin o tarayıcıda yeniden giriş yapmış olur); `config.json`'un ya da bir yedeğin kopyası sızmış
olabilirse bunu kullanın (indirilen yedeklerde anahtar yer almaz). LDAP ya da OIDC
kapalıyken o hesapların oturumları geçersizdir. Tarayıcılar çerezleri porta göre değil host
adına göre tutar; bu yüzden 8080 dışındaki bir portta arayüzün çerez adlarına portun bir
etiketi eklenir (`ser2net_session_1a2b3c4d`), HTTPS'te de `__Host-` öneki: aynı host adıyla
farklı portlardan açılan kurulumlar (yan yana servisler, container'lar, `localhost`'a SSH
tünelleri, filo görünümündeki *Aç* bağlantısıyla aynı adresteki bir eş) birbirinin
oturumunu kapatmaz, aynı adın `https://` adresinden sonra `http://` adresi de çalışır.
2.9'dan önceki girişler geçerli kalır.

**Başarısız girişler** adres başına 5 dakikada 8 (bir IPv6 adresi /64'üyle sayılır; reverse
proxy arkasında proxy güvenilen bir proxy ise her istemcinin kendi adresiyle, değilse tüm
istemcilerin paylaştığı proxy adresiyle), kullanıcı adı başına da hangi
adresten gelirse gelsin ve büyük/küçük harf fark etmeksizin 15 dakikada 10 ile sınırlıdır;
sınırı aşan adres ya da ad, en eski başarısız denemeleri bu süreden eskiyene kadar HTTP 429
alır. Hiçbir şey kalıcı olarak kilitlenmez; LDAP'ta dizine de daha sık sorulmaz, böylece bu
denemeler dizinin kendi hesap kilitleme eşiğinin altında kalır. *Parolanı değiştir*
bölümünde yanlış girilen mevcut parola da hesabın adına sayılır, all.log'a ve denetim
kaydına (`password_change_failed`) yazılır. Parola kontrolleri aynı anda en çok iki, dizin
girişleri dört tane çalışır; çok sayıda istek bekliyorsa yeni bir giriş denenmeden HTTP 429
(*Aynı anda çok fazla giriş deneniyor*) alır. Yerel hesabı olmayan bir adın reddedilmesi de
yanlış bir parola kadar sürer. all.log her başarısız giriş için bir satır tutar, denetim
kaydı da bunları kaydeder; hiçbir hesaba ait olmayan bir kullanıcı adı yazıldığı gibi değil
`(unknown user)` olarak kaydedilir (yanlış alana yazılmış bir parola olabilir). 10 dakikada 20'yi aşan başarısız girişleri denetim kaydı yalnızca sayar ve o 10
dakikanın sonunda tek bir kayıtta toplar; böylece bir deneme seli diğer kayıtları dışarı
itemez. Bir eşlemenin konsolunu ya da hex görünümünü açmak, hesap (açık erişimde: adres),
eşleme ve tür başına 5 dakikada bir kez kaydedilir; 10 dakikada en çok 50 böyle kayıt yazılır,
fazlası aynı şekilde toplanır (all.log her biri için bir satır tutar). Hesap (açık erişimde:
adres) ve eşleme başına aynı anda en çok 4 konsol ve hex görünümü (birlikte) açık olabilir;
eşleme başına 16, toplam 64. Trafiği atılırken 30 saniye hiçbir şey almayan biri kapatılır.
Konsolun WebSocket'i neden kapandığını söyler (sayfa da gösterir): `1013` çok fazla açık,
`4001` eşleme durdu ya da yeniden başladı (sayfa yeniden bağlanır), `4002` çıkış yapıldı ya da
erişim değişti, `4003` 30 sn hiçbir şey almadı, `4004` eşleme silindi, `1008` en başta
reddedildi (oturum yok ya da başka bir sitenin sayfası). Cihaza yazan bir
konsolun kapanışı da kaydedilir (`console_close`, bayt sayısıyla; yazılanın kendisi asla).
Başarısız bir SSO girişi (kimlik sağlayıcı reddetti, yanıtı doğrulanamadı ya da grupları bir rol
vermiyor) kısa bir nedenle `oidc_login_failed` olarak kaydedilir ve yerel ya da LDAP girişi gibi
bildirilir; aynı sınır geçerlidir. Token'ı yüzünden reddedilen bir REST API isteği (token yok,
yanlış ya da süresi dolmuş) adres başına dakikada bir kez `api_auth_failed` olarak kaydedilir
(sonraki kayıt aradakilerin sayısını söyler), 10 dakikada en çok 20 kez. Sayfaya ulaşmadan
reddedilen bir istek (oturum yok, CSRF kontrolü başarısız, oturumsuz bir WebSocket) adres
ve yanıt başına dakikada bir all.log satırı alır, sonraki satır aradaki sayıyı söyler; başka
bir siteden gelen WebSocket'ler toplamda dakikada bir satır alır. Bu kayıtlar ve konsol
sınırları bir adresi olduğu gibi sayar; bağlantı, el sıkışma ve giriş sınırları bir IPv6
/64'ünü tek adres sayar. Adlardaki satır sonları ve diğer kontrol karakterleri (bir eşleme adı, dizinden
gelen bir kullanıcı adı) all.log'a, stdout'a, eşleme log'larına, denetim kaydına ve bildirim
başlıklarına boşluk olarak yazılır; böylece kendi başına bir satır başlatamazlar. 256
karakterden uzun adlar denenmez. İstek gövdeleri de sınırlıdır: giriş, iki adımlı giriş,
kurulum ve çıkış formları 64 KB, yapılandırma içe aktarma (form ya da REST API) 16 MB, bir
küme düğümünün isteği 1 MB, geri kalan her şey (formlar, REST API) 2 MB; daha büyüğü HTTP
413 alır.

**LDAP / OIDC grupları → roller:** bir grup ayarı (admin / operator / viewer grubu) tek bir
grubu adlandırır ve yalnızca o grubun adının tamamıyla eşleşir, asla bir parçasıyla değil.
LDAP'ta bu grubun adı (CN'i, ör. `ser2netweb-admins`), DN'inin baş kısmı
(`cn=ser2netweb-admins,ou=groups`) ya da tam DN'idir; OIDC'de sağlayıcının gönderdiği değer
ya da onun son parçasıdır (`ser2netweb-admins`, Keycloak'un `/team/ser2netweb-admins` değeriyle
ve `CORP\ser2netweb-admins` ile eşleşir). Büyük/küçük harf fark etmez, Türkçe İ/I/ı/i dahil
(`Bilgi İşlem` = `BİLGİ İŞLEM`). Bir grubun adının yalnızca bir parçası olan ayar
(`ser2netweb-admins` için `admins` ya da DN'indeki yalnızca bir OU) rol vermez: o kullanıcı
giriş yaptığında all.log'a ayarı ve grubu belirten bir WARNING yazılır, Ayarlar da o bölümü
kaydedene kadar bunu gösterir. Admin'leriniz yalnızca böyle bir gruptan geliyorsa
`ser2netweb --set-password AD` ile oluşturulan yerel bir admin'le girin (aşağıya bakın) ve
ayarı düzeltin. Grupları artık rol vermeyen bir dizin kullanıcısının bir sonraki girişi,
hâlâ açık olan oturumlarını da kapatır. `{username}@corp.local` ya da `CORP\{username}`
ile AD doğrudan bind'de, grupları okumak için hesap kullanıcı arama tabanında (boşsa
kendi domain'inin tamamında) userPrincipalName / sAMAccountName ile bulunur; *İç içe
grupları da say* (yalnızca AD) kullanıcının başka gruplar üzerinden üyesi olduğu grupları
da ekler.

**LDAP / OIDC hesapları:** dizinden (LDAP) ya da kimlik sağlayıcıdan (OIDC) ilk kez giriş
yapan kişiye burada parolasız bir hesap açılır; rolü her girişte gruplarından yeniden
belirlenir — son admin rolünü elinden alsa bile (all.log o zaman uyarır; `ser2netweb
--set-password AD` yerel bir admin oluşturur). Yerel hesaplar önce gelir: adı (büyük/küçük
harf fark etmeksizin) bir yerel hesabın adı olan bir LDAP/OIDC girişi reddedilir, all.log'a
ve denetim kaydına (`ldap_login_denied` / `oidc_login_denied`) yazılır; böyle bir giriş
yerel hesabı asla devralmaz, SSO hesabına çevirmez ya da rolünü düşürmez. Birini yerel
hesaptan SSO'ya taşımak için önce yerel hesabını silin (başka bir admin kalmalı). LDAP ile
OIDC arasında da aynısı geçerli: öbür yöntemin bir hesabının adıyla yapılan giriş reddedilir
(ikisi farklı kişiler olabilir); kişiyi taşımak için o hesabı silin. Dizinler
gibi ser2netweb de LDAP adlarında büyük/küçük harfe bakmaz (Türkçe İ/ı dahil): `hkilic`,
`Hkilic` ve `HKILIC` tek hesaptır; eski sürümlerin her yazılış için açtığı hesaplar o
kişinin bir sonraki girişinde birleşir (diğer yazılışların oturumları kapanır), *Oturumları
kapat* ve *Sil* hepsine uygulanır. OIDC adları birebir karşılaştırılır. Yeni bir yerel
hesabın adı mevcut bir adla yalnızca büyük/küçük harfte ayrılamaz. LDAP/OIDC adı
yazdırılabilir her metin olabilir (`CORP\jdoe`, `jdoe@corp.local`, `/` ya da `#` içeren
adlar; bu hesaplar da Kullanıcılar panelinden kapatılıp silinebilir); denetim karakteri ya
da görünmez karakter içeren, 255 karakterden uzun ya da parantez içindeki bir adla giriş
reddedilir (nedeni all.log'da).

**Kullanılmayan LDAP / OIDC hesapları:** **Ayarlar → Kullanıcılar** her hesabın son girişini
gösterir (denetim kaydından ve o andan sonraki girişlerden; config.json'a yazılmaz).
Kullanılmayan LDAP/OIDC hesaplarının kaldırılması **varsayılan olarak kapalıdır**: giriş
yapmayı bırakan bir hesap, siz silene kadar kalır. Açmak için aynı yerde *Giriş yapılmayan
LDAP / OIDC hesaplarını kaldırma süresi (gün)* değerini girin (`external_users_expire_days`:
30–3650 gün; 0 = kapalı): o kadar süredir giriş yapmamış LDAP/OIDC hesapları o zaman hemen,
açılışta ve her saat kaldırılır, her biri all.log'a ve denetim kaydına (`user_expired`)
yazılır. Admin'ler, yerel hesaplar ve son kalan hesaplar hiçbir zaman kaldırılmaz; denetim
kaydında hiç girişi olmayan bir hesap ise ancak kayıt o türden girişler için o kadar geriye
gidiyorsa kaldırılır. Bir LDAP/OIDC hesabının silinmesi ya da kaldırılması oturumlarını
hemen kapatır, ama erişime dizin karar verir: eşlenen bir grup ya da varsayılan rol geçerli
oldukça kişinin bir sonraki girişi yeni bir hesap oluşturur.

**OIDC (SSO):** kod isteği PKCE (S256) taşır. Sağlayıcının keşif belgesinde verdiği tüm
adresler (yetkilendirme, token, JWKS) ve yoldaki yönlendirmeler https:// olmalıdır (http://
yalnızca bu makinenin loopback adresine): TLS sonlandıran bir proxy arkasındaki Keycloak
http:// adresler bildirirse SSO girişi reddedilir ve all.log nedenini yazar (Keycloak'ın
proxy / frontend URL ayarlarını düzeltin), çünkü client secret, kod ve imza anahtarları açık
metin giderdi. Sağlayıcı kod yerine bir hatayla dönerse (ör. kullanıcı uygulamaya atanmamış:
`access_denied`) hata ve açıklaması all.log'a yazılır, kullanıcı hata koduna göre bir mesaj
görür; token endpoint'inin hata yanıtları da loglanır. Sağlayıcının doğrulanmamış dediği
(`email_verified: false`) bir e-posta adresi kullanıcı adı olamaz. Keşif belgesindeki issuer
yapılandırılandan farklıysa all.log bir kez uyarır. id_token'ın zamanları (iat / nbf / exp)
2 dakikalık saat farkıyla kabul edilir: bu sunucunun ve sağlayıcının saatlerini senkron tutun
(NTP); bir token zamanı yüzünden reddedilirse all.log bu sunucunun saatinin sağlayıcınınkinden
kaç saniye geri ya da ileri olduğunu yazar.

**SSO redirect URI'si:** **Ayarlar → Tek oturum açma (OIDC)**, sağlayıcıya kaydedilecek
redirect URI'yi gösterir: girilen *Redirect URI*'yi ya da alan boşsa genel URL ayarlıyken
ondan (`<genel URL>/auth/oidc/callback`, Ayarlar → Reverse proxy), değilse sayfanın
isteğinden oluşturulanı (`X-Forwarded-Proto` ya da isteğin şeması, `X-Forwarded-Host` ya da
`Host` — bir listeden ilki —, ardından `/auth/oidc/callback`; `Forwarded` ve
`X-Forwarded-Port` okunmaz, böylece çalışan kurulumların kaydettiği adres değişmez). Bu
adres loopback dışı bir host için http:// ise ya da tarayıcının adresinden farklıysa (arada
adresi değiştiren bir reverse proxy varsa) sayfa uyarır ve tarayıcının adresine göre değeri
gösterir; o değeri *Redirect URI* alanına girin. Her SSO girişinin başlangıcı gönderilen
redirect URI'yi all.log'a yazar.

**TLS üzerinden LDAP (LDAPS / StartTLS):** dizin sunucusunun sertifikası denetlenir.
Sertifika sistemin güvendiği bir CA'dan gelmeli (Linux / Docker: CA paketi; Windows: sertifika
deposu, domain üyesi bir makinede AD CA'sı genellikle zaten oradadır) ve sunucu URI'sindeki
host adını içermelidir: sertifikanın verildiği adı kullanın (`ldaps://dc01.corp.local`; IP
adresini yalnızca sertifika o adresi içeriyorsa). Kendi CA'nız (Active Directory Certificate
Services) ya da self-signed bir sertifika için **Ayarlar → LDAP / Active Directory → CA
sertifika dosyası**'na o CA'nın sertifikasını tam yoluyla girin: PEM ya da Windows'un dışa
aktardığı DER (Docker: dosyayı `/data` volume'una koyup `/data/corp-ca.pem` girin; bir
eşlemenin TLS dosyalarının aksine göreli bir yol veri klasöründe aranmaz); o zaman yalnızca bu dosyadaki sertifikalara güvenilir. Kabul edilmeyen bir
sertifika, nedeni ve ne ayarlanacağıyla all.log'a yazılır, Ayarlar da gösterir; o bağlantı
üzerinden hiçbir şey gönderilmez. *Sunucu sertifikasını denetleme* denetimi kapatır, bu
güvensizdir: ser2netweb ile dizin arasındaki ağdaki herkes parolaları okuyup herhangi biri olarak
giriş yapabilir. Kapalıyken, ayrıca parolalar şifrelenmeden gidiyorsa (StartTLS olmadan
`ldap://`) Ayarlar ve açılış logu uyarır. TLS üzerinden ser2netweb başka bir sunucuya
yönlendirmeyi (referral) izlemez (o sunucunun sertifikası denetlenmeden kalırdı): URI'yi
kullanıcıları ve gruplarını tutan bir sunucuya yöneltin. **2.8.0 ya da daha eski bir
sürümden yükseltince**, sertifikaya güvenilmiyorsa LDAP girişi durur: CA sertifika dosyasını ayarlayın
(yerel hesaplar çalışmaya devam eder; yerel admin yoksa `ser2netweb --set-password AD` ile bir
tane oluşturun).

**İki adımlı giriş (TOTP):** bir hesap açmadıkça kapalıdır. Yerel bir hesap onu **Ayarlar →
İki adımlı giriş**'ten kurar: orada gösterilen anahtarı bir doğrulama uygulamasına (Google ya
da Microsoft Authenticator, Aegis, FreeOTP, KeePassXC, … — elle yazarak ya da `otpauth://`
bağlantısını yapıştırarak veya herhangi bir QR oluşturucuyla QR koda çevirerek; ser2netweb bunun
için bağımlılık eklemez) ekler ve bir kod ile parolasıyla onaylar. Bundan sonra giriş için
parola ve uygulamanın 6 haneli kodu gerekir; hesabın diğer oturumları o anda kapanır. Bir kod
kendi 30 saniyelik adımında ve bir adım öncesi/sonrasında (biraz kaymış bir saat için) ve
yalnızca bir kez kabul edilir; yanlış kodlar yanlış parolalarla birlikte adres başına sayılır,
bir hesap için 5 dakikada beş yanlış kod onu bir süre kilitler. Kodlar saate göre değişir:
sunucunun saatini doğru tutun (NTP). Kapatmak için parola ve bir kod gerekir. **Doğrulama
uygulaması kayboldu:** bir admin **Ayarlar → Kullanıcılar**'dan o hesap için kapatır (*2FA'yı
kapat*, hesabın oturumlarını da kapatır); tek admin için sunucuda `ser2netweb --set-password AD`
yeni bir parola verir ve onu kapatır (aşağıya bakın). LDAP ve OIDC hesapları ikinci adımı
dizinden ya da kimlik sağlayıcıdan alır: MFA bugün de onu zorunlu kılan bir IdP (Keycloak,
Entra ID, Google, …) ile OIDC üzerinden ya da arayüzün önünde kimlik doğrulayan bir reverse
proxy ile mümkündür. REST API token'ları, cluster anahtarı ve parolasız erişim bundan
etkilenmez. Gizli anahtar `config.json`'da tutulur (`users[].totp_secret`, yalnızca açıkken);
2.8 ve öncesi onu atar, hesap o zaman yalnızca parolasıyla giriş yapar.

**Parola unutuldu, giriş yapılamıyor, tarayıcı yok (hesap kurtarma):**
`ser2netweb --set-password AD`, yerel `AD` hesabına yeni parola verir (terminalde iki kez
sorulur; pipe ile verilirse stdin'in ilk satırı okunur), iki adımlı girişini kapatır
(kaybolan doğrulama uygulaması için) ve o hesabın tüm oturumlarını kapatır. Henüz olmayan bir ad **admin** olarak oluşturulur; tek admin bir LDAP/OIDC hesabıysa
ve dizine ulaşılamıyorsa geri dönüş yolu budur. `ser2netweb --sign-out-all` web arayüzündeki
tüm oturumları kapatır. İkisi de ser2netweb dururken de çalışırken de çalışır: çalışan örnek
değişikliği hemen uygular, yeniden başlatmak gerekmez. Yapılandırmada başka hiçbir şey
değişmez, önceki `config.json` `backups/` içinde kalır, işlem denetim kaydına yazılır, gizli
hiçbir şey ekrana ya da loga yazılmaz. Servisle aynı `--data-dir`'i kullanın ve komutu
ser2netweb'in çalıştığı hesapla çalıştırın (root ile çalıştırılırsa kendiliğinden veri dizininin
sahibine geçer):

| Kurulum | Komut |
|---|---|
| kaynak / Linux binary (systemd) | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --data-dir /opt/ser2netweb/data --set-password admin` (`ser2netweb-standalone.service` ile binary: `sudo -u ser2netweb /usr/local/bin/ser2netweb --data-dir /var/lib/ser2netweb --set-password admin`; elle başlatılan: `./ser2netweb-linux-x64 --set-password admin`; henüz taşınmamış bir 2.9.x kurulumu: aynısı `ser2net` ile) |
| Windows (yönetici komut istemi; servis çalışırken de) | `ser2netweb-windows-x64.exe --data-dir C:\ProgramData\ser2netweb --set-password admin` (servisin veri klasörü: `sc qc ser2netweb` gösterir) |
| bir `ser2netweb@.service` örneği | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --no-bootstrap --data-dir /var/lib/ser2netweb/<ad> --set-password admin` |
| Docker | `docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin` (container'ın adı; 2.9.x'in compose dosyası ona `ser2net` diyordu) |

**Tarayıcısız ilk admin:** ilk açılıştan önce `ser2netweb --set-password admin` çalıştırın
(systemd altındaki bir kaynak kurulumda servisin `data/`'yı oluşturan ilk açılışından sonra;
`config.json`'u oluşturur; `--reconfigure` ya da `SER2NETWEB_BIND_IP` aksini söylemedikçe
arayüz `127.0.0.1:8080`'de dinler) ya da Docker'da `SER2NETWEB_ADMIN_PASSWORD_FILE`'ı parolayı
içeren bir dosyaya (Docker secret) yönlendirin; ad için `SER2NETWEB_ADMIN_USER` (varsayılan
`admin`). Değişken yalnızca hiç hesap yokken kullanılır, sonraki açılışlar onu yok sayar.

### LAN cluster

- **İmzalı istekler:** düğümler arasındaki her istek cluster anahtarıyla (ondan türetilen
  bir anahtarla) imzalanır — yöntem, yol, gövde, iki düğümün kimliği, zaman ve tek
  kullanımlık bir nonce — her yanıt da öyle. Bu düğümler arasında anahtarın kendisi hiç
  gönderilmez, ağda yakalanan bir istek (aynı ya da başka bir düğüme) yeniden gönderilemez
  ve bir yanıt değiştirilemez. Düğümlerin saatlerinin aynı olması gerekmez: bir düğüm her eşin saatini
  onun imzalı beacon'larından ve yanıtlarından öğrenir. Reddedilen istekler adres ve
  değişiklik başına bir kez loga (`cluster: refused …`) ve denetim kaydına
  (`cluster_auth_failed`) yazılır.
- **İşlemi kim yaptı:** uzaktan başlat/durdur/yeniden başlat ya da düzenleme iki düğümün de
  denetim kaydına yazılır: tarayıcının giriş yaptığı düğümde kullanıcının adıyla, değişen
  düğümde `cluster-peer:DÜĞÜM/KULLANICI` olarak — gönderen düğümün adı (kurulum adı, yoksa
  host adı; boşluk ve `/` olmadan) ve kullanıcısı, o düğümün imzalı istekte bildirdiği gibi (cluster anahtarına sahip bir düğümün beyanı,
  değişen düğümün bir hesabı değil). 2.8.1 ya da daha eski bir düğümden gelen istek
  `cluster-peer` olarak kalır.
- **Eski düğümler (eski kimlik doğrulama):** 2.8.0 ya da daha eski sürümle çalışan
  düğümler yalnızca ham anahtarı bilir ve onu her istekte gönderir. *Eski kimlik doğrulama*
  işaretliyken (Ayarlar → LAN cluster; kademeli yükseltmede filo bölünmesin diye varsayılan
  olarak açık) bir düğüm bu anahtarı kabul eder ve yalnızca o düğümlerle kullanır: beacon'ı
  daha eski olduğunu söyleyenler (beacon'ın bildirdiği adreste) ve imzalı bir isteği eski
  sürümlerin yaptığı gibi reddeden manuel eşler (imzalı bir isteğe yanıt vermiş bir eş asla).
  LAN adresini bildirmeyen eski bir düğüm (varsayılan rota yok: beacon'ı 127.0.0.1 diyor) diğer
  düğümlerden ancak orada manuel eş olarak eklenince yönetilir; filo görünümü bunu belirtir.
  Filo görünümü bu düğümleri **imzasız anahtar** etiketiyle gösterir ve bir uyarıda listeler.
  **Tüm düğümler yükseltilince bu işareti her düğümde kaldırın.**
- **Anahtar:** ağdaki herkes zayıf bir anahtarı beacon'lardan çevrimdışı tahmin etmeyi
  deneyebilir; anahtar ise bir düğüme diğer tüm düğümlerin eşlemelerini başlatma, durdurma ve
  değiştirme yetkisi verir: en az 16 rastgele karakter kullanın (*Yeni anahtar üret ve
  kaydet* bir tane üretir ve bir kez gösterir). Ayarlar sayfası kayıtlı anahtarı hiç
  göstermez; boş bırakılan alan anahtarı korur.
- **Anahtarı değiştirmek:** *planlı* — her düğümde yeni anahtarı girin (ya da birinde üretip
  kopyalayın), *mevcut anahtarı 7 gün daha kabul et* işaretli kalsın; henüz değiştirilmemiş
  düğümler çalışmayı sürdürür ve filo görünümünde **önceki anahtar** etiketiyle görünür. Tüm
  düğümlere girilince her birinde *Önceki anahtarı artık kabul etme*'yi işaretleyin.
  *Sızdıysa* — *kabul et* işaretini kaldırın, böylece eski anahtar hemen reddedilir, ve
  anahtarı her düğümde değiştirin; o zamana kadar filo görünümü değiştirilmemiş düğümler için
  **cluster anahtarı reddedildi** gösterir, bir uyarı da farklı bir anahtarla yayın yapan
  düğümleri listeler. Yalnızca manuel eşlerin kullanıldığı yerlerde *Diğer düğümleri
  otomatik bul (UDP broadcast)* kapatılabilir.

### Kümeyi yükseltme

- **Önce her düğümü yükseltin, sonra düğümler arasında düzenleyin.** Bir düğüm başka bir
  düğümün eşlemesini kendi formuyla düzenler; bu yüzden iki sürümden birinde olmayan bir ayar
  bu yolla düzenlenemez. 2.9.0'dan itibaren filo görünümü **daha eski sürüm** ya da **daha
  yeni sürüm** çalıştıran bir eşi etiketler, sürümler farklı olduğu sürece bir uyarı onları
  listeler, böyle bir eşin düzenleme formu bunu söyler ve eski bir eşin saklamadığı ayarları
  göstermez; bir eşe yalnızca sürümünün yapabildikleri sunulur (2.6.0'dan önce: yalnızca
  izleme; 2.6.0: başlat, durdur, yeniden başlat, düzenleme yok; 3.4.0'dan önce: canlı ve
  varsayılan ayar yok, değişiklikleri hemen kaydedilir ve *Varsayılan olarak kaydet* ya da
  *Varsayılana dön* sunulmaz).
- **3.4.0'dan eski bir düğüm bir 3.4 düğümünü düzenlerken:** onun bir 3.4 düğümünün
  eşlemesini uzaktan düzenlemesi, başlatması, durdurması ya da yeniden başlatması o düğümde
  canlıdır: eski düğüm "kaydedildi" der, ama orada biri onu varsayılan olarak kaydetmezse
  (panosundan ya da bir 3.4 düğümünün filo görünümünden) değişiklik 3.4 düğümü yeniden
  başlayınca kaybolur. Önce eski düğümleri yükseltin.
- **Eski düğümlerden gelen düzenlemeler:** 2.9.0 düğümü, eski bir düğümün formunun
  gönderemediği her ayarı korur; örneğin MQTT client ID'si (2.9.0'dan önce alanı yok), USB
  kimliği ve Modbus noktalarının `writable` değeri (2.8.0'dan önce), RS-485 (2.6.1 / 2.6.2)
  ve bu sürümün ayarları (veri yok alarmı, MQTT TLS, noktaların seçenekleri, birim
  yönlendirme …). Eski bir
  düğümü düzenlerken o düğümün kendi trace yolunu değiştirmeden geri gönderir; formunun Modbus
  gateway için göstermediği ayarları da (banner, close-on dizgisi, istemci tamponu) gönderir.
- **Yayınlanmış sürümler değişmez:** 2.9.0'dan önceki bir düğüm**den** 2.9.0'dan önceki
  başka bir düğüm**e** yapılan düzenleme hep kaybettiğini kaybeder (böyle her düzenleme MQTT
  client ID'sini siler; 2.7 düğümünün düzenlemesi bir 2.8 düğümünün Modbus noktalarındaki
  `writable` işaretlerini siler). Önce o düğümleri yükseltin, o zamana kadar eşlemelerini
  düğümün kendisinde düzenleyin.
- **Sıra:** düğümleri birer birer yükseltin; *Eski kimlik doğrulama* açıkken (varsayılan)
  2.8.0 ya da daha eski düğümler sonuncusu yükseltilene kadar çalışmaya devam eder; ardından
  bu işareti her düğümde kaldırın (yukarıdaki LAN cluster bölümüne bakın).

---

## Servis olarak çalıştırma

- **Docker:** resmi `Dockerfile` + `docker-compose.yml` (bkz. yukarısı ve
  [`docs/DOCKER.md`](../DOCKER.md)) — `restart: unless-stopped`, `init: true` ve
  `stop_grace_period: 180s` (durdurma isteği ser2netweb'e ulaşır, ser2netweb bu süre içinde
  kapanır: genellikle saniyeler içinde, yalnızca bir önyükleyici işi kaydederken ya da
  webhook sıfırlamalarının güç açma istekleri beklerken daha uzun —
  [Önyükleyici ortamı](#önyükleyici-ortamı)), `/data` volume. Düz `docker run` ile
  çalıştırıyorsanız `--restart unless-stopped --init --stop-timeout 180` ekleyin (var olan
  bir container için: `docker update --restart unless-stopped ser2netweb`).
- **Linux (systemd):** üç unit var — `ser2netweb.service` (kaynak kurulum),
  `ser2netweb-standalone.service` (Linux binary) ve şablon `ser2netweb@.service` (birden çok
  kurulum). Hepsi ser2netweb'i ayrı, yetkisiz bir kullanıcıyla (`ser2netweb`; seri portlar
  için `dialout` grubunda) çalıştırır, hata durumunda 3 sn sonra yeniden başlatır ve sandbox
  içinde tutar (salt okunur sistem, kendine ait `/tmp`, sistem çağrısı filtresi). **root ile
  çalıştırmayın.** `systemctl reload ser2netweb` (ya da `ser2netweb@<ad>`) `config.json`'u
  yeniden okur (bkz. Yapılandırma & durum dosyaları). 2.9.x'e kadar unit'lerin, kullanıcının
  ve klasörlerin adı `ser2net` idi (`ser2net.service`, `/opt/ser2net`, `/var/lib/ser2net`);
  klasik ser2net daemon'unun paketi de kendininkilere bu adları verir. Böyle bir kurulumu
  aşağıdaki *2.9.x'ten yükseltme* taşır. Arch, Manjaro ve EndeavourOS'ta seri grup `uucp`'dir
  ve `dialout` grubu yoktur (unit `status=216/GROUP` ile başlamaz): grubu
  `systemctl edit ser2netweb` ile ayarla (`[Service]`, `SupplementaryGroups=`, ardından
  `SupplementaryGroups=uucp`; `ser2netweb.service`'in yorumunda yazıyor).
  `ser2netweb-install.sh` böyle bir sistemde durur (`dialout` grubu ister): orada binary'yi
  elle kurun. Port açılmıyorsa: [`docs/LINUX-SERIAL.md`](../LINUX-SERIAL.md).
  - `/opt/ser2netweb` altında *kaynak kurulum*: `packaging/systemd/ser2netweb.service`.
    ```bash
    sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo git clone https://github.com/haliskilic/ser2netweb.git /opt/ser2netweb
    sudo cp /opt/ser2netweb/systemd/ser2netweb.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
    İlk açılış `data/` ve `lib/` dizinlerini `ser2netweb` kullanıcısı için oluşturur ve
    paketlenmiş bağımlılıkları `lib/` içine kurar (çevrimdışı). `/usr/bin/python3` olarak
    Python 3.10 ya da daha yenisi gerekir: RHEL / AlmaLinux / Rocky 8 ve 9 ile Debian 11'de
    `ExecStart=` satırını daha yeni bir yorumlayıcıya yönlendirin (RHEL: `dnf install
    python3.11`, ardından `/usr/bin/python3.11`) ya da binary'yi kullanın.
  - *Standalone binary*: `ser2netweb-standalone.service` (her release'e eklenir, `packaging/systemd/`
    altında da var), `ser2netweb.service` adıyla kurulur; verisi systemd'nin oluşturduğu
    `/var/lib/ser2netweb` içindedir. Hepsini `ser2netweb-install.sh` (o da her release'e
    eklenir) yapar: `ser2netweb-linux-x64` (ya da `-arm64`), `ser2netweb-standalone.service`,
    `ser2netweb-install.sh` ve `SHA256SUMS` dosyalarını bir klasöre indirin, sonra
    ```bash
    sudo sh ser2netweb-install.sh                         # web arayüzü 127.0.0.1:8080'de
    sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080   # ya da ağda (orada TLS kullanın)
    ```
    Dosyaları `SHA256SUMS`'a karşı ve binary'nin bu makinede çalıştığını denetler,
    `ser2netweb` kullanıcısını ve `/var/lib/ser2netweb`'i oluşturur, binary'yi
    `/usr/local/bin/ser2netweb`, unit'i `/etc/systemd/system/ser2netweb.service` olarak kurar,
    servisi etkinleştirip başlatır ve yanıt verene kadar bekler. Bir admin'in Ayarlar →
    *Güncellemeler*'de seçtiği yeni sürümü kuran güncelleyicinin unit'leri de onunla gelir
    (*Güncellemeler*, *Linux binary'si: güncelleyici*; `--no-self-update` onları kurmaz).
    Yükseltmek için yeni sürümle yeniden çalıştırın (veri kalır); `--uninstall` servisi,
    güncelleyiciyi ve binary'yi kaldırır (veri ve kullanıcı kalır). Başka bir
    `ser2netweb.service`'i (bir paketinkini, `/opt/ser2netweb`'teki
    bir kaynak kurulumunkini) siz onu durdurup `--replace-unit` vermedikçe gizlemez; `/tmp`'nin
    `noexec` ile bağlı olduğu yerde binary'nin kendini `/var/cache/ser2netweb`'e açmasını
    sağlar (bir drop-in). `--root DIR` dosyaları yalnızca DIR altına hazırlar. Elle aynısı:
    ```bash
    sudo install -m 0755 ser2netweb-linux-x64 /usr/local/bin/ser2netweb
    sudo useradd --system --user-group --home-dir /var/lib/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo cp ser2netweb-standalone.service /etc/systemd/system/ser2netweb.service
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
  - *`.deb` / `.rpm` paketi* (*Linux paketleri*): binary'nin unit'i
    `/usr/lib/systemd/system/ser2netweb.service` olarak `/usr/bin/ser2netweb` ile, hesap ve
    `/var/lib/ser2netweb` onunla birlikte kurulur; `sudo systemctl enable --now ser2netweb`
    başlatır. Aşağıdakiler (`systemctl edit`, `sudo -u ser2netweb …`) onun için de geçerlidir.
  - Web arayüzü, aksi söylenmedikçe `127.0.0.1:8080`'de dinler. Ağdan erişmek için
    `sudo systemctl edit ser2netweb` çalıştırıp aşağıdaki satırları ekleyin (ağ adresinde TLS
    kullanın, bkz. Güvenlik) ve `sudo systemctl restart ser2netweb` yapın:
    ```ini
    [Service]
    Environment=SER2NETWEB_BIND_IP=0.0.0.0 SER2NETWEB_PORT=8080
    ```
    İlk parolayı tarayıcıda ya da `--set-password` ile belirleyin (Güvenlik altındaki
    tablo). Bu tür komutları `ser2netweb` kullanıcısıyla çalıştırın (`sudo -u ser2netweb …`):
    hesap komutları (`--set-password`, `--sign-out-all`, `--reload`) root ile çalıştırılınca
    kendiliğinden veri dizininin sahibine geçer, ama root ile bir açılış ya da
    `--reconfigure` servisin okuyamayacağı dosyalar bırakır. Log'lar:
    `journalctl -u ser2netweb` ve veri dizinindeki `all.log`.
  - Birden çok kurulum için: `packaging/systemd/ser2netweb@.service` şablonu (aşağıda).
  - İsteğe bağlı: `packaging/systemd/ser2netweb.service.d/notify.conf` drop-in'i (`Type=notify`,
    `WatchdogSec=120`) systemd'nin ser2netweb'i ancak eşlemeleri çalışıp arayüzü dinlemeye
    başladığında (ya da yeniden denemeye geçtiğinde) başlamış saymasını ve event loop'u yanıt
    vermeyi bırakınca yeniden başlatmasını sağlar. Ne unit'ler ne `ser2netweb-install.sh` onu
    kurar, release dosyası da değildir (kaynak ağacından alın):
    ```bash
    sudo mkdir -p /etc/systemd/system/ser2netweb.service.d
    sudo cp packaging/systemd/ser2netweb.service.d/notify.conf /etc/systemd/system/ser2netweb.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart ser2netweb
    ```
    (bir örnek için: `ser2netweb@.service.d`). 2.9.0'dan eski bir sürüme dönmeden önce
    kaldırın: eski sürümler hazır olduğunu bildirmez.
- **Windows:** ek bir program gerekmez. Yönetici olarak açılmış bir komut isteminde:
  ```bat
  ser2netweb-windows-x64.exe --install-service
  ```
  Exe kendini `C:\Program Files\ser2netweb\` altına kopyalar (yalnızca yöneticilerin
  değiştirebildiği bir yer; böylece sıradan bir kullanıcı, servisin SYSTEM olarak
  çalıştırdığı dosyayı değiştiremez) ve verisini `C:\ProgramData\ser2netweb\` altında
  tutar (ikisini de yalnızca SYSTEM ve Administrators değiştirebilir).
  Servis (`ser2netweb`) açılışta başlar, kullanıcı oturumu gerektirmez (LocalSystem), çökerse
  ya da hatayla çıkarsa 5 sn sonra yeniden başlar; arayüz adresi ilk kurulumda konsolda
  sorulur. Kaldırmak: `--uninstall-service` (veri klasörü yapılandırma, yedekler, log'lar,
  denetim kaydı ve trace'lerle birlikte kalır: bunları da kaldırmak için klasörü silin);
  birden fazla örnek için `--service-name`. Durdur/başlat: `sc stop ser2netweb` /
  `sc start ser2netweb` ya da *Hizmetler* (services.msc). Yeni bir exe ile
  `--install-service`'i yeniden çalıştırmak servisi yerinde yükseltir ve servisin kullandığı
  veri klasörünü korur. 2.x'in servisi (`ser2net` adlı; `C:\Program Files\ser2net\` ve
  `C:\ProgramData\ser2net\`) varken aynı komut onu taşır: durdurur, `ser2netweb`'i kurar
  (veri 2.x'in varsayılan yerindeyse onu `C:\ProgramData\ser2netweb\`'e taşır), yeni servis
  çalışınca eskisini siler, çalışmazsa her şeyi geri alır; eski güvenlik duvarı kuralının
  ardından yenilenmesi gerekir (docs/WINDOWS.md, *Upgrading from 2.x*).
  Servis arayüzü dinlemeye başlayınca *Çalışıyor* durumuna geçer (o zamana kadar
  *Başlatılıyor*); böylece `--install-service`, başlarken duran bir servisi başarılı
  saymaz, çıkış kodunu ve nereye bakılacağını yazar.
  Başka hostlardan erişmek için gereken güvenlik duvarı kuralı, adres
  değişimi, yükseltme ve imzasız derlemelerdeki SmartScreen uyarısı için
  **[`docs/WINDOWS.md`](../WINDOWS.md)**. Üretimde servisi kullanın: konsol penceresi
  kapatılabilir ya da oturum kapanabilir. Konsol penceresine tıklamak (QuickEdit) çıktıyı
  Esc ya da Enter'a basılana kadar duraklatır; ser2netweb bu sırada iletmeye devam eder,
  yalnızca konsol satırları bekler (bir sınırdan sonra düşürülür ve sayılır; `all.log`
  hepsini tutar).
- **Açılış sırası:** önce yönetim arayüzü hazırlanır. TLS çifti yüklenemezse açılış, hiçbir
  seri port açılmadan durur (nedeni `all.log`'da); böylece yeniden başlatma politikası
  DTR'ye duyarlı kartları döngüde resetleyemez. Arayüzün portu eşlemeler başlamadan
  alınır: arayüzün adres ve portundaki bir eşleme arayüzü engellemek yerine `error` gösterir.
  Arayüzün kendi adresi kullanılamazsa (portu başka bir program tutuyor ya da IP açılışta
  henüz atanmamış) eşlemeler yine başlar, arayüz en fazla 30 sn arayla yeniden dener
  (`all.log` bunu yazar). Arayüzün TCP adres ve portuna bir eşleme, keşif açıkken cluster'ın
  keşif portuna da bir UDP eşleme kaydedilemez (form, REST API, cluster, içe aktarma; kopyanın
  portu bunları atlar).
- **Takılan event loop yeniden başlatılır.** Tüm eşlemeler ve web arayüzü tek bir event
  loop'ta çalışır. Bir çağrı onu bloklarsa ser2netweb 90 sn sonra her thread'in yığınını veri
  klasöründeki `hang.log`'a yazar ve çıkar (kod 70); yeniden başlatma politikası (Docker,
  systemd, Windows servisi) onu yeniden başlatır, sonraki açılış dosyayı `hang.log.1`
  olarak saklar ve `all.log`'a yazar. Süreyi `SER2NETWEB_LOOP_WATCHDOG=<saniye>` değiştirir,
  `0` kapatır. 90 sn, meşgul bir örneğin loop'una dönmesi için gerekenin (yaklaşık bir
  saniye) çok üstündedir; uykuya geçen bir makine ya da duraklatılan bir container
  sayılmaz. `/metrics` loop gecikmesini verir (`ser2net_event_loop_lag_seconds`).
  `/healthz` loop çalıştığı sürece `ok` yanıtı verir ve yalnızca bir canlılık kontrolüdür:
  Docker yanıt vermeyen bir container'ı *unhealthy* olarak işaretler ama bunun için hiçbir
  şeyi yeniden başlatmaz; Kubernetes'te meşgul bir ana pay bırakan bir liveness probe
  olarak kullanın, ör. `livenessProbe: {httpGet: {path: /healthz, port: 8080},
  periodSeconds: 30, timeoutSeconds: 5, failureThreshold: 4}` (TLS ile `scheme: HTTPS`).
- **Çok sayıda eşleme:** çalışan bir eşleme yaklaşık üç dosyayı açık tutar (seri portu,
  dinleyicisi ve log'u), bağlı her istemci için bir tane daha. ser2netweb açılışta yumuşak
  açık dosya sınırını sert sınıra doğru yükseltir (en fazla 65536) ve sonucu log'a yazar
  (`open files: …`); systemd unit'i `LimitNOFILE=65536` ayarlar, Docker'daki düşük bir
  sert sınır `--ulimit nofile=65536` ile yükseltilir. Yapılandırılan eşlemeler sınıra
  yaklaşınca açılış log'unda bir uyarı çıkar.
- **Windows'ta çok sayıda bağlantı:** ser2netweb'in orada kullandığı event loop (`select()`) en
  fazla 512 soketi izler (dinleyiciler, istemciler, arayüz bağlantıları). Bu sınıra
  yaklaşınca yeni bağlantılar log'a bir satır yazılarak reddedilir ve servis çalışmaya
  devam eder. `SER2NETWEB_WINDOWS_LOOP=proactor` ortam değişkeni (servis için: sistem ortam
  değişkeni) böyle bir sınırı olmayan proactor loop'una geçirir; yeni olduğundan,
  güvenmeden önce seri zamanlamayı (ör. Modbus RTU) onunla deneyin. Kullanılan loop açılış
  log'unda yazar.
- **Windows'ta seri yazmalar** Linux'taki gibi cihazı bekler: port başına sürücüye bir anda en
  fazla 8 KiB verilir, böylece ağdan hızlı gönderen biri sürücünün kuyruğunu doldurmak yerine
  seri hattın hızına yavaşlatılır. Bir saniyedir trafiği olmayan bir port 0,5 ms yerine
  10 ms'de bir yoklanır, veri gelir ya da gider gitmez yeniden 0,5 ms'de bir (bir isteğin
  yanıtı gecikmez). Bir seri sürücü bununla sorun çıkarırsa
  `SER2NETWEB_WINDOWS_SERIAL=pyserial` (servis için: sistem ortam değişkeni) pyserial'ın kendi
  yazma biçimine (hız denetimi olmadan) döner; lütfen adaptörü ve sürücüyü bildirin.

### 2.9.x'ten yükseltme

Unit'lerin, kullanıcının ve klasörlerin adı değişti; veri olduğu
gibi kalır (Prometheus metrik adları, `config.json` ve cluster protokolü de değişmedi).
Klasik ser2net daemon'unun `ser2net.service`'ine dokunmayın (paketi
`/usr/lib/systemd/system` altındadır); yalnızca bu projenin eski bir kurulumunun
`/etc/systemd/system`'e koyduklarını kaldırın.

- *`ser2net-install.sh` ile kurulan binary*: yeni sürümün dosyalarını (yukarıdaki gibi)
  indirip `sudo sh ser2netweb-install.sh` çalıştırın. 2.9.x'in `ser2net.service`'ini
  içeriğinden tanır (asla yalnızca adından değil: klasik daemon'unkinin adı da bu),
  durdurup devre dışı bırakır, `/var/lib/ser2net`'i yeni `ser2netweb` kullanıcısı için
  `/var/lib/ser2netweb`'e taşır, `--listen` adresini korur ve eski unit'e ait drop-in'lerinizi
  de taşır (eski adlar için kontrol edin); yeni servis yanıt verince eski unit'i ve
  `/usr/local/bin/ser2net`'i (yalnızca 2.9.x'in binary'si olduğunu söylüyorsa) kaldırır.
  `/var/lib/ser2netweb`'de de veri varsa hiçbir şeyi değiştirmez; tanımadığı bir
  `ser2net.service`'e dokunmaz. `ser2net` kullanıcısı kalır; `--remove-old-user` onu
  kaldırır, ama klasik daemon kuruluyken ya da onunla çalışan bir şey varken yine de
  bırakır. Yeni servis açılmazsa script 2.9.x'e nasıl dönüleceğini yazar.
- *`/opt/ser2net`'te `ser2net.service` ile çalışan kaynak kurulum*: ya olduğu gibi bırakın
  (`ser2net.py` 3.x'i de başlatır; `sudo git -C /opt/ser2net pull` ve
  `sudo systemctl restart ser2net` onu eski adlarla yükseltir), ya da taşıyın:
  ```bash
  sudo systemctl disable --now ser2net
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/data /opt/ser2netweb/lib
  sudo rm /etc/systemd/system/ser2net.service      # yalnızca bu kurulumun unit'i
  sudo cp /opt/ser2netweb/systemd/ser2netweb.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
  ```
  `systemctl edit ser2net` ile yapılmış drop-in'ler (dinleme adresi, `uucp`, 1024 altı
  portlar) `/etc/systemd/system/ser2net.service.d/` altındadır: önce onları taşıyın
  (`sudo mv /etc/systemd/system/ser2net.service.d /etc/systemd/system/ser2netweb.service.d`).
- *`ser2net@.service` kurulumları*, her biri için (burada `line1`):
  ```bash
  sudo systemctl disable --now ser2net@line1
  sudo mkdir -p /var/lib/ser2netweb /etc/ser2netweb
  sudo mv /var/lib/ser2net/line1 /var/lib/ser2netweb/line1
  sudo mv /etc/ser2net/line1.env /etc/ser2netweb/line1.env    # varsa
  sudo cp /opt/ser2netweb/systemd/ser2netweb@.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb@line1
  ```
  systemd taşınan klasörü ilk açılışta `ser2netweb` kullanıcısına verir
  (`StateDirectory=`). `/etc/ser2net/` klasik daemon'un da klasörüdür: yalnızca
  `<ad>.env` dosyalarını taşıyın. Hiç kurulum kalmayınca `sudo rm
  /etc/systemd/system/ser2net@.service`.
- Eski `ser2net` kullanıcısı, artık onunla çalışan bir şey kalmayınca silinebilir
  (`sudo userdel ser2net`); klasik ser2net daemon'u kuruluysa silmeyin: paketi de bu adda
  bir hesap kullanıyor olabilir.

### 1024 altı portlar

**1024 altı portlar** (Modbus/TCP'nin 502'si, 80 ya da 443'te web arayüzü): Linux bu
portlarda yalnızca root'un ya da `CAP_NET_BIND_SERVICE` yetkisi olan bir sürecin
dinlemesine izin verir; iki unit de ser2netweb'i yetkisiz bir kullanıcıyla çalıştırır. Böyle
bir porttaki eşleme panoda bir ipucuyla başarısız olur, 1024 altındaki bir admin arayüzü
portu için açılışta uyarı çıkar (web arayüzü başlayamaz). İzin vermek için servise
yalnızca bu yetkiyi `sudo systemctl edit ser2netweb` ile verin, ardından
`sudo systemctl restart ser2netweb`:
```ini
[Service]
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
```
Unit'lerdeki `NoNewPrivileges=true` ile çalışır; eşleme düzenleyebilen herkes bundan sonra
1024 altındaki boş her portta dinleyebilir. python3'e `setcap cap_net_bind_service=+ep`
işe yaramaz (`NoNewPrivileges` dosya yetkilerini yok sayar) ve bu hakkı makinedeki her
Python programına verir. Ya da 1024 ya da üstünde bir port kullanın. Host ağında Docker:
`SER2NETWEB_LOW_PORTS=1` ([`docs/DOCKER.md`](../DOCKER.md#ports-and-networking)).

### Aynı makinede birden çok kurulum

Her kurulumun kendine ait olması gerekenler:

- **veri klasörü** (`--data-dir`): aynı klasördeki ikinci bir ser2netweb açılışta durur. Yeni
  bir kurulum için veri klasörünü kopyalamayın — kopyanın cluster kimliği (filo görünümü o
  zaman "bu kurulumun bir kopyası" uyarısı gösterir) ve oturum anahtarı aynıdır: yeni
  kurulumu boş başlatıp eşlemeleri içe aktarın (**Ayarlar → Eşlemeleri dışa / içe aktar**).
- **web arayüzü portu:** konsoldaki seçici (ilk açılış, `--reconfigure`,
  `--install-service`) önerdiği portu dener; başka bir program (başka bir kurulum) onu
  kullanıyorsa bunu söyler ve ilk boş portu önerir; elle yazdığınız seçim yine kabul
  edilir. Terminalsiz bir ilk açılış (servis, container) portunu korur ve uyarıyı log'a
  yazar. Portu dolu olan arayüz eşlemelerini yine başlatır ve port boşalana kadar dener.
  Seçici olmadan: `SER2NETWEB_BIND_IP` + `SER2NETWEB_PORT`.
- **eşleme portları ve seri cihazlar:** bir TCP/UDP portu ve bir seri cihaz tek bir
  kuruluma aittir. Portunu ya da cihazını başka bir program tutarken kaydedilen eşleme
  saklanır ve arayüz neden başlamadığını söyler; yeniden denenir ve portu boşalınca
  başlar.
- **ad:** **Ayarlar → Yönetim arayüzü → Bu kurulumun adı** (ya da `SER2NETWEB_NODE_NAME`) —
  bildirimler, tarayıcı sekmesi, üst bar ve filo görünümü hangi kurulum olduğunu söyler.
- içe aktarılan, MQTT'ye yayın yapan eşlemelerin kendi **id**'leri olmalı: ayarlanmış bir
  client id ve Sparkplug edge node id'si (boşsa eşlemenin adı) — broker, id'sini başka bir
  istemcinin aldığı istemcinin bağlantısını keser, bir grupta aynı id'li iki Sparkplug
  düğümü de host uygulamasını şaşırtır.

Tarayıcı, farklı portlardaki kurulumların (`http://host:8080`, `http://host:8081`)
oturumlarını ayrı tutar; 2.8 ve öncesi bir host adı başına tek oturum paylaşıyordu, onlara
farklı host adlarıyla (IP adresi ve ad) ya da ayrı tarayıcı profilleriyle girin.

- **Windows:** `ser2netweb-windows-x64.exe --install-service --service-name line2`
  (verisi `C:\ProgramData\ser2netweb\line2` altında) (ve her servis için bir güvenlik duvarı
  kuralı: [docs/WINDOWS.md](../WINDOWS.md)).
- **Linux (systemd):** `packaging/systemd/ser2netweb@.service` şablonu her ad için bir kurulum
  çalıştırır; verisi `/var/lib/ser2netweb/<ad>` altında, adresi `/etc/ser2netweb/<ad>.env`
  içinde durur (`SER2NETWEB_BIND_IP=0.0.0.0`, `SER2NETWEB_PORT=8081`); kurulum adı
  bildirimlerdeki adı olur. Unit'i ve paketlenmiş bağımlılıkları bir kez, bağımlılıkları her
  yükseltmeden sonra da yeniden kurun (kurulumlar `--no-bootstrap` ile başlar ve `lib/`
  güncel değilken açılış log'ları uyarır):
  ```bash
  sudo cp /opt/ser2netweb/systemd/ser2netweb@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo install -d -o ser2netweb -g ser2netweb /opt/ser2netweb/lib
  sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py        # her yükseltmeden sonra yeniden
  sudo systemctl enable --now ser2netweb@line1 ser2netweb@line2
  ```
  (2.9.x'in `ser2net@.service` kurulumları: Servis olarak çalıştırma altında *2.9.x'ten
  yükseltme*.)
- **Docker:** her kurulum için ayrı bir container; her birinin kendi volume'ü,
  `container_name`'i ve yayınlanan portları (`8081:8080`), adı için de `SER2NETWEB_NODE_NAME`
  (ya da `hostname:`) ([docs/DOCKER.md](../DOCKER.md)).

### Saat senkronizasyonu

ser2netweb her tarihi sistem saatinden alır ve saati hiçbir zaman ayarlamaz (systemd unit'i
bunu yasaklar: `ProtectClock=true`). Yanlış bir saat `all.log`, `audit.log`, trace'ler ve
yedek adlarına yanlış zaman yazar; 15 günlük log kırpmasında ve bir saklama süresi ayarlıysa
eski log'ların ve yedeklerin silinmesinde yanlış satırların ya da yedeklerin kalmasına veya
silinmesine yol açabilir (en yeni 50 yedek adlarına göre seçilir, geri giden saat bunu
değiştirmez);
tarih kontrollerini de bozar: oturumlar, iki adımlı giriş kodları, SSO ve TLS sertifikaları
(MQTT, SMTP, webhook'lar, SSO ve saat yanlışken üretilmiş bir self-signed sertifika). Bir
şeyin ne kadar süredir çalıştığı (uptime, bağlantı süreleri, cluster'ın eş listesi) hiçbir
saat atlamasından etkilenmeyen bir saatle ölçülür.

**ser2netweb çalışırken ayarlanan saat** (elle, geç yetişen saat senkronizasyonuyla, bir VM
ana makinesi tarafından) fark edilir: sistem saati 5 saniyede bir, hiçbir atlamadan
etkilenmeyen bir saatle karşılaştırılır; 1 saniye ya da daha büyük bir sıçrama yönü ve
büyüklüğüyle `all.log`'a yazılır, denetim kaydına işlenir (`clock_step`; dakikada en fazla
bir satır, kaç tane daha olduğunu da söyler), çalışan her trace'te zamanların sıçradığı yere
bir `!!` satırıyla işaretlenir, `/metrics`'te sayılır (`ser2net_clock_steps_total`;
`/api/v1/status` içinde `clock_steps`) ve isteğe bağlı **Sistem saati değiştirildi**
bildirimi olarak gönderilir. NTP'nin saati yavaşça kaydırması atlama sayılmaz, uykudan ya
da hazırda bekletmeden uyanma da: karşılaştırma saati uykuda geçen süreyi de sayar (Linux'ta
`CLOCK_BOOTTIME`, macOS'te `CLOCK_MONOTONIC`, Windows'ta `GetTickCount64`).

- **Linux:** `systemd-timesyncd` ya da `chrony` çalışsın ve makinenin ulaşabildiği bir NTP
  sunucusuna baksın; internete kapalı bir tesis ağında yerel bir sunucuya (bir router, bir
  domain controller, bir GPS zaman sunucusu): `/etc/systemd/timesyncd.conf` içinde
  `NTP=10.0.0.1` ya da `/etc/chrony/chrony.conf` içinde `server 10.0.0.1 iburst`. Saatin
  senkron olup olmadığını `timedatectl` gösterir.
- **Raspberry Pi ve RTC'si olmayan diğer kartlar** (Pi 3/4; Pi 5'in RTC'si pil ister): NTP
  yanıt verene kadar saat geçmişte bir zamandan başlar. `fake-hwclock` (Raspberry Pi OS'ta
  kurulu gelir) açılışta en azından son kaydedilen zamanı geri getirir; bir RTC modülü
  gerçek zamanı korur.
- **Windows:** Windows Time hizmeti: `w32tm /config /manualpeerlist:10.0.0.1
  /syncfromflags:manual /update`, ardından `w32tm /resync`; kaynağını `w32tm /query /status`
  gösterir. Domain üyesi bir makine zamanını domain controller'lardan alır.
- **Docker:** container host'un saatini kullanır: host'u senkron tutun. (Saat dilimi
  ayrıdır: `TZ`, bkz. [`docs/DOCKER.md`](../DOCKER.md).)
- **Açılışta saati beklemek:** systemd unit'i ağı bekler, saat senkronunu beklemez; NTP
  sunucusu olmayan bir ağda ser2netweb aksi hâlde hiç başlamazdı. Yine de beklemek için
  `systemd-time-wait-sync.service`'i etkinleştirin ve `systemctl edit ser2netweb` ile
  `After=time-sync.target` ve `Wants=time-sync.target` ekleyin.
- **ser2netweb neyi kontrol eder:** saat en yeni yapılandırma yedeğinden, `config.json`'un son
  değişikliğinden ya da bu sürümün yapıldığı tarihten gerideyse açılış log'una bir WARNING
  yazılır. Ayarlar → *Yönetim arayüzü* sunucunun saatini (UTC ve saat dilimiyle yerel saat),
  admin'ler için aynı uyarıyı ve bu tarayıcının saati sunucununkinden 2 dakikadan fazla
  farklıysa bir not gösterir.

---

## Güncellemeler

ser2netweb yeni bir sürüm çıkıp çıkmadığına kendisi bakar (Ayarlar → *Güncellemeler*;
`config.json`'da `updates`) ve admin'lerine haber verir: panoda sürümü, sürüm notlarının
bağlantısını ve, bu kopya sürümü kendi kendine kurabiliyorsa **Kur** düğmesini, kuramıyorsa bu
tür kurulumun nasıl güncelleneceğini gösteren bir şerit; aynısı Ayarlar → *Güncellemeler*'de
ve `GET /api/v1/updates`'te, isteğe bağlı *Yeni ser2netweb sürümü* (`update_available`)
bildirimi olarak da her sürüm için bir kez. Bir admin tıklamadan ya da komut vermeden hiçbir
şey kurulmaz; *Bildir* modunda o zamana kadar hiçbir şey indirilmez de (aşağıda: *Bir sürümü
kurmak*); bir yama sürümünü kendiliğinden, bakım penceresinde kuran yalnızca *Otomatik*
moddur (aşağıda: *Otomatik kurulumlar*). Daha yeni bir sürümün ilk açılışı isteğe bağlı
*ser2netweb güncellendi* (`update_installed`) bildirimini gönderir.

**Ne zaman, ne.** Varsayılan mod *Bildir*, açılıştan 15 ila 45 dakika sonra, sonra her 24
saatte bir kontrol eder (*Kontrol aralığı*, 1–168 saat; üstüne rastgele en çok bir saat,
böylece birçok düğüm aynı anda sormaz); bu, yeniden başlatmalardan sonra da sürer (sonraki
zaman `update-state.json`'da tutulur). *Şimdi kontrol et* (Ayarlar, admin token'ıyla
`POST /api/v1/updates`, en çok dakikada bir) hemen kontrol eder; `ser2netweb --check-update`
komut satırından kontrol eder (çıkış 0: güncel, 2: daha yeni bir sürüm var, 1: kontrol
başarısız ya da sürüm reddedildi), mod *Kapalı* iken ve ser2netweb çalışırken de. Bir kontrol
GitHub'ın API'sine en son sürümü `User-Agent: ser2netweb` ve önceki yanıtın ETag'iyle sorar,
bu kurulum hakkında hiçbir şey göndermez; GitHub'ın adres başına saatte 60 API isteği sınırına
uyulur (sınıra takılan bir kontrol GitHub'ın verdiği zamana kadar bekler). Tam olarak neyin
gönderildiği: [PRIVACY.md](../PRIVACY.md#host-dışına-neler-çıkar). *Kapalı*
(`"updates": {"mode": "off"}`): hiçbir şey kontrol edilmez, gönderilmez, dosya yazılmaz.
Hiçbir zaman önerilmez: bir ön sürüm, daha yeni olmayan bir sürüm.

**Gerçekten o sürüm mü?** ser2netweb'in kendine ait bir imza anahtarı yoktur; bir sürüme GitHub
üzerinden güvenilir. Her sürümde `update-manifest.json` vardır (kurulabilir her dosyanın adı,
boyutu ve SHA-256'sı); sürümün `SHA256SUMS`'u ve GitHub API'sinin her dosya için gösterdiği
SHA-256 ile tutmalı, ayrıca GitHub'da manifestoyu o etiket için `release.yml`'nin derlediğine
dair bir onay (attestation) bulunmalıdır (`gh attestation verify update-manifest.json -R
haliskilic/ser2netweb` aynısını imzalarıyla birlikte kontrol eder). Dosyaları tutmayan bir sürüm
*reddedilir*: öyle gösterilir, uyarı olarak loglanır, hiçbir zaman önerilmez. Onayı olmayan ya
da başka bir iş akışını gösteren bir sürüm *doğrulanamadı* olarak gösterilir (nedeniyle);
GitHub'ın API'sine sorulamazsa kontrol bunu söyler ve devam eder. Yama / ara / büyük sürüm
ayrımı sürüm numarasından gelir (3.2.0 → 3.2.1 yama, → 3.3.0 ara, → 4.0.0 büyük sürüm).

**Kaynaklar** (*Kaynaklar*, satır başına bir tane, bu sırayla sorulur; ilk yanıt veren
geçerlidir):
- `github` — GitHub'daki sürümler (varsayılan);
- `folder <yol>` — bir sürümü tutan klasör: internet erişimi olmayan makineler için bir ağ
  paylaşımı (`\\sunucu\paylasim\ser2netweb`, `/mnt/share/ser2netweb`). İnterneti olan bir
  makinede `ser2netweb --make-update-mirror KLASÖR` ile doldurun (en son sürüm ya da
  `--version X`): manifestoyu, `SHA256SUMS`'u ve kurulabilir her dosyayı indirir; manifestoyu
  ikisiyle ve her dosyanın GitHub onayıyla, her dosyanın boyutunu ve SHA-256'sını kontrol eder;
  zaten orada olanı korur, manifestoyu en son yazar ve yerini aldığı sürümün dosyalarını
  kaldırır (klasördeki başka hiçbir şeyi değil). Sonraki sürüm için yeniden çalıştırın
  (zamanlanmış bir görev ya da cron);
- `url <adres>` — aynı dosyalar bir web sunucusunda (`https://mirror.lan/ser2netweb/`);
- `peer <düğüm>` — LAN cluster'ın doğruladığı bir sürümü aktaran başka bir düğümü (kimliği
  ya da adı; aşağıda *Başka bir küme düğümünden*).

Bir klasörün ya da web sunucusunun dosyaları, *Bir klasörün ya da web sunucusunun dosyalarını
GitHub'daki sürümle karşılaştır* işaretliyken (varsayılan) GitHub'daki aynı sürümün
manifestosuyla karşılaştırılır: farklıysa reddedilir, GitHub'a ulaşılamazsa *doğrulanamadı*
olarak kalır (bir admin karar verir). İnternet erişimi olmayan bir ağda işareti kaldırın:
klasöre o zaman ayarlandığı gibi güvenilir ve GitHub'a hiçbir şey gönderilmez. *Bakım
penceresi* (günler, başlangıç, süre), *Otomatik* modun bir sürümü kurduğu zamandır (aşağıda:
*Otomatik kurulumlar*).

**Başka bir küme düğümünden.** Bir LAN cluster'da (Ayarlar → *LAN cluster*, her düğümde aynı
anahtar), *Mod*'u *İndir* olan ve GitHub'a, bir klasöre ya da bir web sunucusuna ulaşan bir
düğüm, doğruladığını diğer düğümlere aktarır; böylece internet erişimi olmayan ya da her biri
GitHub'a gitmemesi gereken makineler ondan güncellenir. Kontrolü bir sürüm bulunca, eşlerinin
ihtiyaç duyduğu dosyaları da indirir — her düğüm, kurulumunun bir sürümün hangi dosyasını
aldığını ve güncellemeyi kendisi kurup kurmadığını cluster'a söyler —, her birini sürümün
manifestosuyla karşılaştırır (GitHub'dan, kendi dosyası gibi onayıyla) ve veri klasöründe
`updates/relay/<sürüm>/` içinde saklar: yalnızca en yeni sürüm, en çok 1 GiB; daha yeni bir
sürüm geldiğinde, mod artık *İndir* olmadığında ya da cluster kapandığında silinir. Diğer
düğümlere `peer <düğüm>` kaynağını verin (aktaran düğümün Ayarlar → *LAN cluster*'da görünen
kimliği ya da adı). Onların kontrolü o düğüme sürümün manifestosunu ve `SHA256SUMS`'unu sorar;
dosya ondan indirilir ve yalnızca manifestodaki boyut ve SHA-256 ile tutarsa saklanır. GitHub'a
ulaşılabildiği ve karşılaştırma işaretli olduğu sürece manifesto, bir klasördeki gibi,
GitHub'ınkiyle aynı olmalıdır. GitHub'a ulaşılamadığında sürüme aktaran düğüm kefil olur — onu
onaylarıyla GitHub'dan almış ya da bir klasörünkini GitHub'ınkiyle karşılaştırmıştır — ve sürüm
doğrulanmış sayılır; karşılaştırmamış bir düğüm (karşılaştırması kapalı bir klasör) onu
*doğrulanamadı* olarak bırakır, bir admin'in onayına. Yalnızca cluster anahtarı olan düğümler
sorabilir (istekleri ve yanıtlar onunla imzalanır); bir oturum ya da API token'ı hiçbir şey
alamaz. Aktaran düğüm dosyasını edinmeden soran bir düğüme bu söylenir; aktaran düğüm dosyayı o
zaman indirir ve soran düğüm beş dakika sonra yeniden kontrol eder. **systemd altındaki Linux
ikili dosyası** başka bir düğümden gelen sürümü sözüne güvenerek almaz: root'un kurulum
programı onu ancak güvendiği kaynaklardan birinde (`/etc/ser2netweb/update-trust.json` başka
kaynak saymıyorsa GitHub) aynı sürüm varsa kurar ve düğümden gelen dosyayı o kaynağın
manifestosuyla karşılaştırır; Ayarlar → *Güncellemeler* bunu söyler.

**Bir sürümü kurmak.** Kurulum kendi programını değiştirebiliyorsa, kontrolün bulduğu sürümü
bir admin tek tıkla kurar: panodaki şeritte ya da Ayarlar → *Güncellemeler*'de *X.Y.Z sürümünü
kur…*, admin token'ıyla `POST /api/v1/updates/install` ya da komut satırında
`ser2netweb --update`.

| Kurulum | Sürümü ne kurar | Yeniden başlatma |
|---|---|---|
| Windows servisi (exe'den `--install-service`) | servisin kurulum programı olarak yeni exe: servisi durdurur, exe'yi değiştirir ve servisi başlatır | kendiliğinden; yeni sürüm önceki gibi çalışmazsa önceki exe geri gelir |
| `ser2netweb-install.sh` ile kurulan Linux binary'si | root'un güncelleme unit'i; sürümü root'un güvendiği kaynaklardan bir kez daha doğrular | kendiliğinden; yeni sürüm önceki gibi çalışmazsa önceki binary geri gelir |
| Elle çalıştırılan Windows exe'si ya da Linux binary'si | program dosyası yerinde değiştirilir (önceki `<ad>.previous` olarak kalır) | ser2netweb'i siz yeniden başlatırsınız |
| pip / pipx (sanal ortam ya da kullanıcının kendi paketleri) | ser2netweb'i çalıştıran Python ile `python -m pip install --upgrade <doğrulanmış wheel>`; pip değişen bağımlılıkları ayarlı olduğu dizinden alır | ser2netweb'i siz yeniden başlatırsınız; yeni sürüm önceki gibi çalışmazsa önceki sürüm yeniden kurulur (bir sonraki yeniden başlatmadan itibaren o çalışır) |
| diğer her şey (`.deb` / `.rpm`, AUR, winget, Scoop, Chocolatey, Homebrew, snap, Docker, bir dağıtımın paketi, kaynak kod kopyası) | ser2netweb değil: kendi aracı, şeridin gösterdiği komutla (aşağıda *Elle güncelleme*) | |

İlk dördünden biri bunu o an yapamıyorsa (pip yok, sistemin yönettiği bir Python ya da
`--target` klasörü, hesabın yazamadığı bir program klasörü, güncelleme unit'leri kurulu
değil) sayfa nedenini söyler ve onun yerine komutu gösterir. Tıklamadan sonra olanlar:

1. **Önceki adım.** Sayfa bir kurulumun neleri yarıda keseceğini listeler: USB/IP üzerinden
   ödünç verilmiş bir CAN hattı adaptörü, süren bir yakalama, oynatma, test işi ya da zaman
   çizelgesi kaydı, bir eşlemenin süreli kaydı, onay bekleyen yüklenmiş bir eşleme içe
   aktarması, varsayılan olarak kaydedilmemiş canlı değişiklikler (yeniden başlatma onları
   düşürür). Ancak *Yine de kur* (`"force": true`) ile devam eder. Kaç istemcinin
   bağlantısının kesileceğini de söyler.
2. **İndirme ve doğrulama.** Sürümün bu kuruluma ait dosyası veri klasöründe
   `updates/staged/<sürüm>/` içine konur (*İndir* modunda zaten oradadır): geçici bir adla
   yazılır ve ancak manifestodaki boyut ve SHA-256 ile tutarsa saklanır. Kaynaklar o anda
   yeniden sorulur; yani kurulan, kaynakların o an sunduğu sürümdür. GitHub'dan kurulumda
   hem manifestonun *hem de* o dosyanın onayı (attestation) şarttır: eksik olan ya da başka
   bir iş akışını veya etiketi gösteren bir onay sürümü reddettirir; sorulamayan bir API
   (ulaşılamıyor, istek sınırı) "sonra yeniden dene" demektir, asla "sorun yok" değil.
   GitHub ile karşılaştırılamayan (*doğrulanamadı*) bir klasör, web sunucusu ya da küme
   düğümü sürümü,
   ancak bir admin o sürüm için onay kutusunu işaretledikten sonra kurulur
   (`"approve_unverified": true`); kimin onayladığı `staged.json`'da ve denetim kaydında
   (`update_approve`) saklanır.
3. **Devir.** `config.json` `backups/` içine alınır, çalışan eşlemeler ve açık CAN hatları
   not edilir, denetim kaydına `update_install` yazılır (kim, hangi sürümden hangisine) ve
   kurulum programı işi devralır. Aynı anda tek güncelleme yapılır.
4. **Yeni sürüm kendini kontrol eder.** İlk açılışında, önceden çalışan eşlemeler ve CAN
   hatları yeniden çalışana ve yönetim arayüzü dinlemeye başlayana kadar en çok 90 saniye
   bekler ve bunu bildirir. Bir servisin kurulum programı bu bildirimi 120 saniye bekler:
   gelmezse ya da "önceki gibi değil" derse önceki sürümü geri koyar ve başlatır (*geri
   alındı*); bir pip / pipx kurulumunun yeni sürümü önceki sürümü kendisi yeniden kurar
   (aşağıda *pip / pipx: geri dönüş yolu*). Kurulum sürerken kendini yenileyen sayfa sonunda
   *X.Y.Z sürümüne güncellendi* ya da neden olmadığını gösterir; pano da bir gün boyunca
   gösterir. Bildirimler *ser2netweb
   güncellendi* (`update_installed`) ve *Güncelleme başarısız* (`update_failed`, nedeniyle);
   denetim kaydında `update_installed` ya da `update_failed` bulunur.

Hiçbir zaman kurulmaz: çalışan sürüm ya da daha eskisi, bir ön sürüm, dosyaları tutmayan bir
sürüm, kontrolün önerdiğinden başka bir sürüm, bu sürümden kendi kendine güncellenmediğini
söyleyen bir sürüm. Kurulumu başarısız olan bir sürüm kendiliğinden yeniden indirilmez; bir
admin yeniden deneyebilir, sonraki sürüm ise her sürüm gibi ele alınır.

**Modlar.** *Bildir* (varsayılan): kontrol eder ve haber verir; sürüm, bir admin kurduğunda
indirilir. *İndir*: kurulum onu kurabiliyorsa sürümü bulunur bulunmaz indirir ve doğrular;
böylece sonradan kurmak bir an sürer ve ağ gerektirmez. *Otomatik*: *İndir* gibi, ayrıca bu
düğümün kendisinin doğruladığı bir yama sürümünü bakım penceresinde kendiliğinden kurar; ara
ya da büyük bir sürüm bir adminin onayını bekler (aşağıda: *Otomatik kurulumlar*). *Kapalı*:
hiçbir şey.

**REST.** `GET /api/v1/updates` yanıtında `install` vardır: `available` (ve neden olmadığı:
`why`), `kind`, `restarts`, `state` (`idle`, `downloading`, `staged`, `installing`,
`waiting-restart`, `installed`, `failed`, `rolled-back`) ile onun `version`, `detail` ve
`progress` alanları, `staged` (indirilmiş sürüm) ve `last` (son kurulum). Bu yanıtı her
token okuyabildiği için içinde klasör, adres ya da başka bir yol bulunmaz: yerlerinde `…`
durur (ayrıntılar Ayarlar → *Güncellemeler*'de ve `all.log`'da). Admin token'ıyla
`POST /api/v1/updates/install` `{"version": "X.Y.Z"}` (ayrıca `"force"`,
`"approve_unverified"`) kurulum başlayınca 202, aksi halde 409 döner: `busy` (bir kurulum
sürüyor, ya da `busy` neyi yarıda keseceğini listeler), `not_found` (önerilen sürüm bu
değil), `not_installable` (nedeni `detail`'de), `approval_needed`, `updates_off`. REST API
sürümü 1.6.0'dır, özellikleri `update-install` ve `update-auto` (`install.auto` ve
`POST /api/v1/updates/approve`: aşağıda *Otomatik kurulumlar*).

**Komut satırı.** `ser2netweb --update` aynı kurallarla kontrol eder, indirir, doğrular ve
kurar; mod *Kapalı* iken ve ser2netweb çalışırken de. Kurmadan önce sorar (`--yes`: sormadan);
`--version X.Y.Z` yalnızca o sürümü kurar; `--from KLASÖR` sürümü, `config.json`'daki kaynaklar
ne olursa olsun, bir klasörden alır (USB bellekteki bir ayna). Doğrulanamayan bir sürüm ancak
soruda sürüm numarası yazılırsa ya da `--yes --version X.Y.Z` ile kurulur. ser2netweb'i
yeniden başlatan bir kurulum programı beklenir ve sonucu yazılır; çıkış kodu 0: kuruldu ya da
daha yenisi yok, 1: kurulmadı. Komut nelerin çalıştığını bilmez: o veri klasörüyle çalışan
bir ser2netweb güncellemeyi birkaç saniye içinde kuruluyor olarak gösterir, hangi eşlemelerin
ve CAN bus'ların çalıştığını yeni sürümün kendi kontrolü için ona not eder ve nasıl bittiğini
bildirir; çalışan biri yoksa yeni sürümün kendi kontrolü, açılabilmesidir. Windows servisi
için servisin exe'sini yönetici
komut isteminden servisin veri klasörüyle (`--data-dir`) çalıştırın; `ser2netweb-install.sh`
ile kurulan Linux binary'sinde `sudo ser2netweb --update` sürümü root'un güncelleyicisine
verir.

**Elle güncelleme** (ser2netweb'in sürümü kendisinin kurmadığı yerde şeridin gösterdiği;
`ser2netweb --about` türünü söyler):

| Kurulum | Güncelleme |
|---|---|
| Elle çalıştırılan Windows exe'si | `ser2netweb-windows-x64.exe`'yi indir, `SHA256SUMS` ile karşılaştır, exe'yi değiştir |
| Windows servisi | yeni exe, yönetici komut isteminden: `ser2netweb-windows-x64.exe --install-service` (yerinde, veri kalır) |
| `ser2netweb-install.sh` ile kurulan Linux binary'si | yeni binary, unit, betik ve `SHA256SUMS` tek klasöre, sonra `sudo sh ser2netweb-install.sh` |
| Elle kurulan Linux binary'si | binary'yi değiştir, yeniden başlat |
| Depodan `.deb` / `.rpm` | `sudo apt update && sudo apt install --only-upgrade ser2netweb`, `sudo dnf upgrade ser2netweb`, `sudo zypper update ser2netweb` |
| Dosyasından `.deb` / `.rpm` | `sudo apt install ./ser2netweb_X.Y.Z_amd64.deb`, `sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm` |
| AUR | `yay -Syu ser2netweb-bin`, sonra `sudo systemctl try-restart ser2netweb` |
| pip / pipx | `pipx upgrade ser2netweb` ya da `python -m pip install --upgrade ser2netweb`, sonra yeniden başlatma |
| Homebrew | `brew upgrade ser2netweb && brew services restart ser2netweb` |
| Snap | kendini günceller; hemen: `sudo snap refresh ser2netweb` |
| winget / Scoop / Chocolatey | `winget upgrade haliskilic.ser2netweb`, `scoop update ser2netweb`, `choco upgrade ser2netweb` (servis: `--install-service` yeniden) |
| bir dağıtımın paketi | dağıtımın paket yöneticisi (sürümü daha sonra gelebilir) |
| Docker | `docker compose pull && docker compose up -d` |
| kaynak kod kopyası | `git pull` (ya da yeni kaynak kodun üzerine açılması), sonra yeniden başlatma |

**Windows: exe güncellemeyi kendisi kurduğunda.** Bir servis çalıştırdığı exe'yi
değiştiremez; bu yüzden indirilen exe'yi kendi kurucusu olarak başlatır
(`<veri>\updates\staged\<sürüm>\ser2netweb-windows-x64.exe --apply-update`); bu süreç servis
durduğunda da çalışmayı sürdürür. Dosyayı sürümün manifestosu ve `SHA256SUMS` ile bir kez
daha karşılaştırır ve şunları reddeder: SYSTEM ve Administrators dışında bir hesabın
değiştirebildiği bir yer (veri klasörü, onun üstünde böyle bir hesabın yeniden
adlandırabildiği bir klasör, `%ProgramFiles%\ser2netweb`), kurulu olandan daha yeni olmayan
bir sürüm, bir güncelleme sürerken ikincisi. Sonra servisi durdurur, yeni exe'yi
`%ProgramFiles%\ser2netweb\ser2netweb.exe`'nin (adlandırılmış bir serviste `<ad>.exe`) yerine
koyar, servisi başlatır ve yeni sürümün eskisi gibi çalıştığını bildirmesini en çok iki dakika
bekler. Yeni sürüm başlamazsa, bir sorun bildirirse ya da hiçbir şey bildirmezse yerine
geçtiği exe geri konur ve yeniden başlatılır (*geri alındı*). Her adım
`<veri>\updates\update.log` dosyasındadır. Başarılı bir güncellemeden sonra yerine geçilen exe,
bir sonraki güncelleme başarılı olana kadar `ser2netweb.exe.previous` olarak kalır; ona elle
dönmek için yönetici komut isteminden:

```
sc stop ser2netweb
move /y "%ProgramFiles%\ser2netweb\ser2netweb.exe.previous" "%ProgramFiles%\ser2netweb\ser2netweb.exe"
sc start ser2netweb
```

(`move` komutunu `sc query ser2netweb` STOPPED dedikten sonra verin; eski bir sürümün daha
yeni bir `config.json` ile ne yaptığı:
[Yapılandırma & durum dosyaları](#yapılandırma--durum-dosyaları) içinde *Eski bir sürüme
dönmek*). Elle çalıştırılan bir exe, klasörüne yazılabiliyorsa kendi dosyasını değiştirir:
çalışan exe `ser2netweb.exe.previous` olarak yeniden adlandırılır, yenisi onun adını alır ve
ser2netweb yeniden başlatılana kadar eski sürüm olarak çalışmayı sürdürür; geri dönmek için
onu durdurup iki dosyaya eski adlarını verin.

**pip / pipx: geri dönüş yolu.** pip onu değiştirmeden önce çalışan sürüm, veri klasöründe
`updates/previous/` içinde bir wheel olarak saklanır; wheel, pip'in kurduğu haliyle sürümün
kendi dosyalarından yapılır (her biri pip'in onun için not ettiği SHA-256 ile karşılaştırılır;
bunun için hiçbir şey indirilmez). Bu klasör ve içindekiler hiçbir zaman bir bağlantı
üzerinden kullanılmaz, yalnızca hesabın kendisine aitse ve başka kimse yazamıyorsa
kullanılır; root olarak çalıştırılan `ser2netweb --update` bunları veri klasörünün sahibi
olarak yazar. pip'in kurduğu, sürüm de kopya da, dosyanın önce SHA-256'sı kontrol edilen özel
bir kopyasıdır. Yeni sürüm, güncellemeden sonraki açılışında önceki gibi
çalışmazsa (kendi kontrolü, yukarıda 4. adım) bu kopyayı yeniden kurar
(`python -m pip install --force-reinstall --no-deps --no-index`), bunu söyler (*geri alındı*,
`update_failed`) ve yeniden başlatılana kadar çalışmayı sürdürür: önceki sürüm bir sonraki
yeniden başlatmadan itibaren çalışır. Yeni sürümün her açılışı, yapılandırması okunur okunmaz,
eşlemeleri ve CAN hatları başlamadan sayılır; o kontrolü bitiremeyen (ilk 90 saniyesinde
durdurulan ya da çöken) iki açılıştan sonraki üçüncü açılış kopyayı orada, hiçbir şey
çalışmadan yeniden kurar ve yukarıdaki gibi sürer. Başarılı geçmiş bir kontrolü sayım asla
geri almaz. pip'in yeni sürüm için değiştirdiği bağımlılıklar olduğu gibi kalır. Kopya bir
sonraki güncellemeye kadar kalır; ona elle dönmek için ser2netweb durdurulmuşken:
`python -m pip install --force-reinstall --no-deps <veri klasörü>/updates/previous/ser2netweb-<sürüm>-py3-none-any.whl`.
Kopya yapılamıyorsa (paketin bir dosyası pip onu kurduktan sonra değiştirilmiş), güncelleme
bu geri dönüş yolu olmadan sürer ve log bunu pip çalışmadan önce söyler. Açılışı sayılmadan
önce (yapılandırmasını okurken ya da daha önce) başarısız olan ya da takılan yeni bir sürüm
kendiliğinden geri dönmez: o komutu kullanın.

**Bir küme:** panodaki küme paneli her düğümün sürümünü, güncelleme halkasını ve güncelleme
kontrolünün ne bulduğunu listeler (3.3.0'dan önceki düğümler: bir tire); her düğüm kendi
kaynaklarından kendisi kontrol eder (aralarında başka bir düğüm olabilir: yukarıda *Başka bir
küme düğümünden*). Bir admin bir sürümü düğümlerin birinden birkaç düğüme kurdurabilir:
aşağıda *Kümeyi güncellemek*; birkaç düğüm her sürümü önce alabilir, diğerleri onu ancak
orada iyi çalışınca kendiliğinden kurar: aşağıda *Güncelleme halkaları*.

### Kümeyi güncellemek

Bir admin, bir düğümden, LAN cluster'ın diğer düğümlerine bir sürümü birbiri ardına
kurdurur: panodaki küme paneli → *Düğümleri güncelle…* (bir düğüm bir sürümü alabildiğinde
oradadır) ya da `POST /api/v1/updates/rollout`. Her düğüm yine kendisi karar verir ve yalnızca
kendi güncelleme kontrolünün önerdiği ve kendisinin doğruladığı sürümü kurar.

- **Hangi düğümler.** Bir düğüm başka bir düğümden güncellenebilir, eğer çevrimiçiyse ve bu
  düğümle bağlantısı imzalıysa (2.8.0 ya da daha eski bir sürümü çalıştıran bir düğüm
  değilse), güncellemeleri *Kapalı* olmayan 3.3.0 ya da daha yeni bir sürüm çalıştırıyorsa,
  kurulumu bir sürümü kendisi kurup kendisi yeniden başlıyorsa (Windows servisi,
  `ser2netweb-install.sh`'nin Linux binary'si), daha eski bir sürüm çalıştırıyorsa — ve
  kendi admin'i izin veriyorsa: `updates` içinde `"allow_peer_install": true` (o düğümde
  Ayarlar → *Güncellemeler*; varsayılan kapalı). Bu düğüm o ayar olmadan da katılır (dağıtımı
  onun admin'i başlatır), kendi kontrolü sürümü öneriyorsa. Form diğer her düğümün neden
  alamadığını söyler.
- **Bir düğüm neyi kabul eder.** Cluster anahtarıyla imzalı, sürümü, dağıtımı ve hangi
  düğümde kimin istediğini adlandıran bir istek; başka hiçbir şey (kaynak, dosya, yol ya da
  hash yok). Kontrolü o sürümü henüz önermeyen bir düğüm bir kez kontrol eder. Sürümü
  yalnızca kendisi doğruladıysa kurar (GitHub'ın onayları ya da bir klasörün veya web
  sunucusunun GitHub'ınkilerle karşılaştırılmış dosyaları): yalnızca başka bir düğümün
  kefil olduğu, doğrulanamayan ya da yapılandırıldığı gibi güvenilen bir sürüm o düğümün kendi
  admin'ini bekler; bir ön sürüm, aynı ya da daha eski bir sürüm veya orada kurulumu daha
  önce başarısız olmuş bir sürüm hiç kurulmaz. Bir minor ya da major sürüm kurulur — dağıtım
  admin'in onayıdır — ve o düğümün denetim kaydı bunu söyler (`update_approve`); onun
  `update_install` kaydı kimin istediğini adlandırır (`KULLANICI@DÜĞÜM (rollout KİMLİK)`).
- **Sıra.** *İlk* olarak seçilen düğüm (yoksa ilki) tek başına güncellenir; yeni sürümü
  çalıştırıp kendi kontrolü iyi geçince diğerleri panelin sırasıyla, *İlkinden sonra aynı
  anda düğüm sayısı* (1 ile 5) kadarı birlikte, bu düğüm en son gelir. Bir kurulumun yarıda
  keseceği bir şeyin çalıştığı bir düğüme (bir kayıt, bir oynatma, ödünç verilmiş bir CAN
  adaptörü) yarım saat boyunca her dakika yeniden sorulur, sonra atlanır — ya da *Bir
  düğümde kurulumun yarıda keseceği bir şey çalışıyorsa da* ile yine de güncellenir. Sırası
  geldiğinde çevrimdışı olan, reddeden (nedeniyle) ya da meşgul kalan bir düğüm *atlanır*;
  bu bir başarısızlık değildir. Güncellemesi başarısız olan, geri alınan ya da 20 dakika
  boyunca bir şey söylemeyen bir düğüm dağıtımı durdurur: başka hiçbir düğüme sorulmaz ve
  isteğe bağlı *Güncelleme başarısız* (`update_failed`) bildirimi onu adlandırır.
- **İlerleme.** Panel her düğümün durumunu — bekliyor, soruldu, kuruluyor, kuruldu,
  başarısız, geri alındı, atlandı — ve nedenini, dağıtım sürerken ve sonra gösterir.
  *Durdur* başka hiçbir düğüme sormaz; sorulmuş olanlar bitirir. Veri klasöründeki
  `updates/rollout.json` dağıtımı tutar: bu düğüm yeniden başladığında — en son gelen kendi
  güncellemesi için ya da başka bir nedenle — dağıtım sürer, son dağıtım bir sonraki
  başlayana kadar gösterilir. Bu düğümün denetim kaydında `update_rollout_start` (sürüm,
  düğümler, aynı anda kaçı, zorlandı mı), `update_rollout_stop` ve `update_rollout_end`
  (nasıl bittiği) bulunur.
- **REST** (admin token'ı): `GET /api/v1/updates/rollout` (dağıtım ya da `{"state":
  "none"}`); `POST /api/v1/updates/rollout`, `{"version": "X.Y.Z", "nodes": ["<id>", …],
  "canary": "<id>", "batch": 1, "force": false}` ile — düğümlerin ID'leri (her birinde
  Ayarlar → *LAN cluster*; bu düğümün kendisi için kendi ID'si) —, 202 ya da 409
  `cluster_off`, `busy` (biri sürüyor), `not_found` (hiçbir düğümün kontrolü o sürümü
  bulmadı), `not_eligible` (`nodes`: her birinin nedeni); `POST
  /api/v1/updates/rollout/stop`. REST API 1.6.0'ın `update-rollout` özelliği vardır.

### Otomatik kurulumlar

*Otomatik* modda (Ayarlar → *Güncellemeler* → *Mod*; `"mode": "auto"`) ser2netweb yeni bir
sürümü *İndir* gibi indirir ve doğrular; onu yalnızca şunların hepsi tutuyorsa kendiliğinden
kurar:

- bir **yama sürümüdür** (3.3.0 → 3.3.1);
- **bu düğüm onu kendisi doğruladı**: GitHub'dan, manifestonun ve bu kurulumun dosyasının
  onaylarıyla; bir klasörden, bir web sunucusundan ya da başka bir küme düğümünden ancak bu
  düğüm sürümü GitHub'dakiyle kendisi karşılaştırdıysa. Yalnızca onu aktaran küme düğümünün
  sözüne dayanan bir sürüm (burada GitHub'a ulaşılamıyor), GitHub'la karşılaştırılmamış bir
  klasör sürümü (karşılaştırma işaretsiz) ve *doğrulanamadı* olan bir sürüm kendiliğinden
  kurulmaz;
- kurulum **ser2netweb'i kendisi yeniden başlatır**: Windows servisi, `ser2netweb-install.sh`
  ile kurulan Linux binary'si (bu sonuncusunda root'un güncelleyicisinin güvendiği bir
  kaynaktan gelen bir sürüm: GitHub ya da `update-trust.json`'un listeledikleri). pip ve elle
  çalıştırılan bir program sürümü indirir ve *kurulmaya hazır* der: bir admin kurar ve
  ser2netweb'i yeniden başlatır;
- bu sürümün kurulumu burada daha önce hiç başarısız olmadı ve sürüm bu sürümden kendi
  kendine güncellenebiliyor (`min_from`);
- **bakım penceresinin içindedir**: işaretli günlerde, *Başlangıç*tan (sunucunun yerel
  saatiyle) *Uzunluk* dakika boyunca; gece yarısını geçen bir pencere başladığı güne aittir,
  saatin değiştiği bir günde bir saat kısa ya da uzun olabilir. Her gün 1440 dakika, her zaman
  demektir. Aynı pencereli düğümler hep birden yeniden başlamaz: her biri pencerenin en çok
  yarısı (en çok 30 dakika) kadar sonra başlar, düğüm kimliğine göre hep aynı (Ayarlar →
  *Güncellemeler*'in ve şeridin gösterdiği saat bu düğümün kendi başlangıcıdır); pencerenin
  son beş dakikasında hiçbir şey başlamaz;
- **yarıda keseceği hiçbir şey çalışmıyordur** (*Kur*'un listeledikleri: ödünç verilmiş bir
  CAN adaptörü, bir yakalama, bir tekrar oynatma, bir iş, bir zaman çizelgesi kaydı, bir
  eşlemenin zamanlı yakalaması, onay bekleyen bir içe aktarma; varsayılan olarak
  kaydedilmemiş canlı değişiklikler onu bekletmez: log satırı yeniden başlatmanın kaç
  tanesini düşürdüğünü söyler); öyleyse pencere bitene kadar
  beş dakikada bir yeniden bakar, sonra bir sonraki pencereyi bekler.

Sonra bir adminin *Kur*'u gibi kurar (yedek, devir, yeni sürümün kendi kontrolü, geri alma);
denetim kaydında (`update_install`) isteyen olarak `auto` yazar. Her sürüm için her pencerede
bir kez dener: devredilemeyen bir kurulum (örneğin doğrulandıktan sonra değişmiş bir
indirilmiş dosya) bir sonraki pencerede yeniden denenir; geri alınan ya da başarısız olan
kendiliğinden yeniden denenmez (bir admin kurabilir). Ayarlar → *Güncellemeler* ve panodaki
şerit neyi ve ne zamandan itibaren beklediğini söyler.

**Onaylar.** Ara ya da büyük bir sürüm ve bu düğümün kendisinin doğrulamadığı bir sürüm bir
adminin onayını bekler: şerit ve Ayarlar → *Güncellemeler* nedenini söyler (*ara sürüm*,
*yalnızca cluster düğümü N tarafından doğrulandı*, *doğrulanmadı*, *GitHub'la
karşılaştırılmadı*); *Kur*'un (şimdi) yanında **Bakım penceresi için onayla** vardır.
Onaylanan bir sürüm bir sonraki pencerede yukarıdaki kurallarla kurulur (`auto (approved by
<admin>)` olarak; doğrulanamamış olan o zaman indirilir ve onay `staged.json`'unda tutulur);
**Onayı geri çek** onu geri alır. Bir onay bu düğümde tek bir sürüm içindir: `update-state.json`'da
ve denetim kaydında (`update_approve`, `update_unapprove`) tutulur; o sürüm kurulunca ya da
kontrol başka bir sürüm önerince düşer. *Yeni ser2netweb sürümü* bildirimi ve log böyle bir
sürüm için "approval needed" der.

**Geceleri kapatılan bir düğüm.** *Bu düğüm penceresi sırasında kapalıysa*
(`window.missed`): *bir sonraki pencereyi bekle* (`wait`, varsayılan) ya da *başladıktan kısa
süre sonra kur* (`at-start`): son penceresi sırasında çalışmayan bir düğüm, açılışından on
dakika sonra, aynı kurallarla, bir sonraki pencere başlayana kadar kurar.

**Başka düğümler.** *LAN cluster'ın başka bir düğümünün bir admini burada bir sürüm
kurdurabilsin* (`allow_peer_install`, varsayılan kapalı) küme panelinden bir dağıtım
içindir. Böyle bir istek sürümü söyler, başka hiçbir şeyi değil; yalnızca küme anahtarıyla
imzalıysa (2.8.0 ya da daha eski bir düğümden asla), yalnızca bu düğümün kendi kontrolünün
önerdiği ve kendisinin doğruladığı sürüm için ve yalnızca kendini yeniden başlatan bir
kurulumda kabul edilir; ara ya da büyük bir sürüm olabilir (denetim kaydında isteyenle
birlikte `update_approve` vardır) ve o admin öyle derse burada çalışanı yarıda kesebilir.
Kapalıyken böyle bir istek reddedilir.

**REST.** `GET /api/v1/updates` yanıtında `install.auto` vardır (başka bir modda `null`):
`state` (`off`, `nothing`, `manual`, `approval-needed`, `waiting-download`,
`waiting-window`, `waiting-busy`, `install`, `installing` ve 3.5.0'dan beri `waiting-ring`:
aşağıda *Güncelleme halkaları*), `why`, onay nedenleri `reasons`
(`minor`, `major`, `relay`, `unverified`, `unchecked`), `approved` (`by`, `at`), `window`
(`in`, bir sonrakinin başladığı `next_at`, `ends_at`, `missed`, `catching_up` ve `node_at`:
bu düğümün ne zamandan itibaren kurduğu, içinde bulunduğu ya da bir sonraki pencerede kendi
başlangıcı veya telafiye başladığı an), `next_try_at` ve `ring` (aşağıda *Güncelleme
halkaları*). Admin token'ıyla
`POST /api/v1/updates/approve` `{"version": "X.Y.Z"}` (`"approve": false` onayı geri çeker)
durumla 200, aksi halde 409 döner: `not_auto` (başka bir mod: `POST /api/v1/updates/install`
ile kurun), `not_found`, `not_needed` (bu düğümün kendisinin doğruladığı bir yama sürümü),
`updates_off`. `config.json`'da:

```json
"updates": {"mode": "auto", "allow_peer_install": false,
            "window": {"days": ["mon", "tue", "wed", "thu", "fri"], "start": "02:00",
                       "length_min": 60, "missed": "at-start"}}
```

### Güncelleme halkaları

Bir LAN cluster'da birkaç düğüm bir sürümü önce alabilir, diğerleri onun orada iyi
çalışmasını bekler. Sürümler ve geldikleri yer aynı kalır (GitHub, bir klasör, bir web
sunucusu, başka bir düğüm); yalnızca *Otomatik* modun onu *ne zaman* kurduğu değişir. Ayarlar →
*Güncellemeler* → *Güncelleme halkası* (`updates.ring`, `updates.ring_wait_days`):

- **Erken** (`"ring": "early"`): bu düğüm bir sürümü eskisi gibi alır — yukarıdaki
  *Otomatik kurulumlar*'ın kurallarıyla ya da admini kurdukça. Kümenin birkaç düğümünü erken
  işaretleyin: bir test tezgâhı, durabilecek bir hat, her kurulum türünden bir tane.
- **Ana** (`"ring": "main"`, varsayılan): *Otomatik* mod burada bir sürümü, yukarıdaki her
  kuralın yanında **halka kapısı** da açıksa kendiliğinden kurar:
  - bu düğümün son 24 saatte haber aldığı her erken halka düğümü o sürümü (ya da daha
    yenisini) iyi çalıştırıyor: güncellemeden sonraki kendi kontrolünü geçti (başka bir yolla —
    paket yöneticisi, Docker, elle — güncellenmiş bir düğümde böyle bir kontrol yoktur) ve son
    açılışından beri yarım saattir çalışıyor; durmadan yeniden başlayan bir düğüm hiç sayılmaz.
    Daha yeni bir sürüm, ancak o düğümde bu sürümün kurulumu başarısız olmadıysa sayılır;
  - hiçbir erken halka düğümünde kurulumu başarısız olmadı ya da geri alınmadı. Her düğüm,
    kurulumu kendisinde başarısız olan sürümleri (nedenini değil) kümeye söyler; böylece bu,
    düğüm o arada daha yeni bir sürüme geçmiş ya da bu düğüm o sırada uzakta olsa da görülür.
    Böyle bir sürüm **bekletilir**: burada kendiliğinden kurulmaz ve bu, o düğümden ses gelmese
    ya da düğüm erken halkadan çıksa da o sürüm için hatırlanır; bunu yalnızca aynı sürümün o
    düğümde, o zaman hangi halkada olursa olsun, daha sonra tutan bir kurulumu kaldırır. Bir
    sonraki sürüme yeniden bakılır;
  - bir erken halka düğümünün onu iyi çalıştırdığı hiç görüldü: bu düğümün hiç ses alamadığı
    bir erken halka hiçbir şeyi açmaz (yoksa LAN'ı kesebilen herkes kapıyı açabilirdi);
  - ses alınan hiçbir erken halka düğümü, başka bir düğümün de kullandığı bir düğüm kimliği
    kullanmıyor (tek bir kurulumun kopyaları; küme paneli bunu gösterir): yanıtları
    birbirinden ayırt edilemez, bu yüzden kapı bekler ve her kopyaya kendi kimliği verilene
    kadar o kimliği söyler;
  - ve bir erken halka düğümünün onu iyi çalıştırdığı ilk görüldüğünden beri *Ana halka en az
    şu kadar bekler* (`ring_wait_days`, 0–60 gün, varsayılan 0) geçti — bu düğüm, bunu ilk
    gördüğü andan sayar; bakılacak erken halka düğümü yoksa bu düğümün kontrolünün sürümü
    bulduğu andan.
- 24 saatten uzun süredir ses gelmeyen bir erken halka düğümü beklenmez (*ses yok* olarak
  listelenir); ancak son ses geldiğinde o sürümü kuruyorduysa ya da onu çalıştırıp kendi
  kontrolü hâlâ sürüyorduysa sürümü bekletir. Bir haftadır ses gelmeyen düğüm unutulur
  (başarısız olduğu sürümler hatırlanmaya devam eder, kurarken sesi kesildiği sürüm de:
  o sürüm, o düğümün daha sonra onu tutan bir kurulumuna kadar bekletilir); bütün erken halka
  düğümleri
  unutulunca kümenin erken halkası yok sayılır.
- Erken halka düğümü ve bekleme yoksa (varsayılan; daha eski bir sürümden yükseltilen her
  düğümde de böyle) kapı eskisi gibi hep açıktır: bir admin düğümleri erken işaretleyene ya da
  bir bekleme koyana kadar hiçbir şey bekletilmez. LAN cluster'ı açık, *Otomatik* moddaki ana
  halka düğümü yine de bir sürüm önerilirken diğer düğümlerin yanıtlarını saatte bir okur
  (aşağıda *Düğümler nereden bilir*).

Kapı bir admini bekletmez: **Kur** sürümü hemen kurar, küme panelinden bir dağıtıma
(yukarıda *Kümeyi güncellemek*) da sorulmaz. Ara ya da büyük bir sürümün **onayı**
(yukarıda *Onaylar*) onu açmaz: onaylanan bir sürüm de kapıyı, sonra da pencereyi bekler.
*Bildir* ve *İndir* modlarında hiçbir şey kendiliğinden kurulmaz; kapı bilgi için gösterilir.

**Ne gösterir.** Panodaki şerit ve Ayarlar → *Güncellemeler* ana halkanın neyi beklediğini
söyler: *Bu düğüm (ana halka) ser2netweb X sürümünü <tarih> tarihinde kendiliğinden kurar*
(beklemenin sonu ya da ondan sonraki penceredeki bu düğümün saati; bir adminin onayını da
bekleyen bir sürüm için *onaylandıktan sonra, <tarih> tarihinde*), *… erken halka onu
çalıştırınca kendiliğinden kurar: A: evet, B: henüz değil (3.4.0 çalıştırıyor)* ya da
*Bekletiliyor: erken halkadaki A düğümünde ser2netweb X geri alındı* — yanında **Kur** ile.
Küme panelinin düğüm tablosunda bir *Halka* sütunu vardır (erken, ana; halkası olmayan 3.5.0
öncesi bir düğüm için —) ve erken halkanın düğümleri önce listelenir. Log, bir sürümün halkayı
beklediğini ve kapısının açıldığını ya da onu beklettiğini söyler; denetim kaydında
`update_ring_open` ve `update_ring_hold` vardır (*Otomatik* mod).

**Düğümler nereden bilir.** Her düğüm halkasını, küme panelinin zaten okuduğu yanıtında kümeye
söyler (`/api/cluster/local`: `update-rings` yeteneği, `updates.ring` — güncellemeleri
*Kapalı* iken de — ve `updates.failed`, kurulumu kendisinde başarısız olan sürümler). Ana
halkadaki bir düğüm bu yanıtları yalnızca bir sürüm önerilirken ve yalnızca bağlantısı küme
anahtarıyla imzalı düğümlerden okur; başka hiçbir şey sorulmaz, hiçbir şey LAN'ın dışına
çıkmaz. *Otomatik* modda en çok 15 dakikada bir sorar — halka hiçbir şeyi değiştirmezken
(bekleme yok, bilinen erken halka düğümü yok, not edilmiş başarısızlık yok) saatte bir — ve bir
sürümü kendiliğinden kurmadan hemen önce bir kez daha. *Bildir* ve *İndir* modlarında yalnızca
panosu, Ayarlar → *Güncellemeler* ya da REST API halkayı gösterirken, en çok 15 dakikada bir
sorar; erken halkadaki bir düğüm hiç sormaz. Her erken halka düğümünün son yanıtını (adı,
sürümü, kurulum durumu, son kurulumu, kendisinde başarısız olan sürümler ve ondan en son ne
zaman ses geldiği) ve sürüm başına onu ne zaman bulduğunu, bir erken halka düğümünün onu ilk
ne zaman iyi çalıştırdığını ve hangilerinde başarısız olduğunu `update-state.json`'da tutar;
böylece yeniden başlatma hiçbir şeyi unutturmaz (saat ileri gitmişse oradaki saatten sonraki bir
zaman şimdi sayılır). 3.5.0 öncesi bir
düğümün halkası yoktur ve beklemez; iki ayarı tanımaz (logu onları bilinmeyen olarak not eder)
ve `config.json`'u kaydederken onları dışarıda bırakır; `config.json` onları yalnızca varsayılan
değilken yazar.

**REST.** `GET /api/v1/updates` yanıtında `install.auto.ring` vardır (*Otomatik* mod):
`ring`, `wait_days`, `gate` (`open`, `waiting`, `held`), ilgili sürüm (`version`), `why`,
`ready_at` (beklemenin bittiği ya da biteceği an), `waiting_for` (onu henüz iyi
çalıştırmayan erken halka düğümleri), `early` (unutulmamış her erken halka düğümü: `id`,
`node`, `version`, `state` — `healthy`, `checking`, `installing`, `behind`, `failed`,
`rolled-back`, `shared` (düğüm kimliğini başka bir düğüm de kullanıyor), `silent` — ve
`heard_at`), `held_by` ve `hold` (`failed`, `rolled-back`,
`silent`); kapı açık değilken `install.auto.state` `waiting-ring`'dir. REST API 1.8.0'da
`update-rings` özelliği vardır. `config.json`'da:

```json
"updates": {"mode": "auto", "ring": "main", "ring_wait_days": 3}
```

### Filo güncellemeleri

![Filo güncellemeleri](../screenshots/tr/07-fleet.png)

**Filo güncellemeleri** sayfası (üst çubuktaki *Filo güncellemeleri*, yalnızca adminler;
`/fleet`) tek bir tabloda bu düğümü, LAN cluster'ın düğümlerini (cluster açıkken) ve orada
adresi ve bir REST API token'ıyla eklenen **uzak düğümleri** gösterir: her birinin ne
çalıştırdığını, nasıl kurulduğunu ve kendini güncelleyip güncellemediğini, güncelleme
kontrolünün ne bulduğunu (sürüm; yama / ara / büyük; beklediği bir onay, *Otomatik* modun
durumu ve halka kapısı), güncelleme halkasını, en son ne zaman yanıt verdiğini ve durumunu —
*ulaşılabilir*, *ulaşılamıyor*, *token reddedildi*, *sertifika değişti* (ya da
*onaylanmadı*). Her ser2netweb'de bu sayfa vardır; ayrı bir program yoktur.

**İşlemler.** Düğümleri işaretleyin, sonra:

- **Yenile** onlara yeniden sorar;
- **Şimdi kontrol et** her birine yeni sürüm kontrolü yaptırır (kendi *Şimdi kontrol et*'i
  gibi: en çok dakikada bir);
- **Onayla** her birinin önerdiği sürümü (ya da *Sürüm*'de seçileni) onun bakım penceresi
  için onaylar (*Otomatik* mod: yukarıda *Onaylar*);
- **Kur** onu her birine şimdi kurar — her düğümün önerdiği sürümü ya da *Sürüm*'de seçileni,
  onu öneren düğümlere —, bu düğümü en son (yeniden başlar);
- **Dağıt**, küme panelinin dağıtımıdır (yukarıda *Kümeyi güncellemek*), işaretli düğümler
  üzerinde, uzak düğümler de dahil: önce bir düğüm, sonra *aynı anda düğüm sayısı* kadarı,
  ilk hatada durarak; *Bir düğümde … çalışıyorsa da* oradaki gibidir.

Her düğümün sonucu (yapıldı, atlandı ve nedeni, başarısız oldu ve nedeni) bir sonraki işleme
kadar *Son işlem*'de görünür; denetim kaydında `fleet_check`, `fleet_approve`, `fleet_install`
(kim, sürüm, her düğümün sonucu), dağıtım için `update_rollout_*` kayıtları vardır; her
düğümün kendi denetim kaydı kimin istediğini yazar. *Her düğümün neyi almadığı ve nedeni*
gerisini listeler.

**Her kurulum türü ne yapabilir.** Windows servisi ve `ser2netweb-install.sh`'in Linux
binary'si bir sürümü kendi kendine kurar ve yeniden başlar: *Kur* ve *Dağıt*. pip / pipx ve
elle çalıştırılan bir exe ya da binary onu kurar, ardından elle yeniden başlatılmalıdır
(*Kur*; bir dağıtım onları dışarıda bırakır). `.deb` / `.rpm` / AUR paketleri, Docker, winget,
Scoop, Chocolatey, Homebrew, snap, bir dağıtımın paketi ve kaynak kod kopyası kendi kendine
hiçbir şey kurmaz: tablo o düğümde çalıştırılacak **komutu** gösterir (*Kurulum* → *Komut*),
*Kur* da onları bu komutla atlar.

**Cluster düğümlerine**, küme panelinin sorduğu gibi imzalı cluster çağrılarıyla sorulur:
*Kur* ve *Dağıt* yalnızca o düğümün admini izin verdiyse (*Kümenin başka bir düğümünün
admini … buraya kurdurabilsin*, `allow_peer_install`); *Şimdi kontrol et* ve *Onayla* da aynı
ayar açıkken 3.5.0 ve sonrası düğümlerde (daha eski bir düğümde aynı kuralla yalnızca Kur ve
Dağıt).

**Uzak düğümlere** — başka bir ağın ya da bu düğümün cluster'ında olmayan bir düğüme — bu
düğümün onlar için sakladığı token'la REST API'leri üzerinden sorulur.

- **Düğüm ekle…:** adresi (`https://sunucu:port`, web arayüzünün adresi; bir ters vekil
  arkasındaysa bir yol da), isteğe bağlı bir ad (yoksa kendi adı) ve **Güncelleme kurabilir**
  (varsayılan işaretli; işaretsiz: *yalnızca izleme* — sayfa onu gösterir ve yeniler, başka
  hiçbir şey yapmaz). *Bağlan* ona `GET /api/v1/health` sorar (token'sız) ve
  **sertifikasının SHA-256 parmak izini** gösterir: onu o düğümde Ayarlar → *Yönetim arayüzü
  için TLS* bölümünde gösterilenle karşılaştırın ve düğüme ait olduğunu işaretleyin. Sonra
  token'ı:
  - **o düğümde oluşturulmuş bir token'ı yapıştırın:** oradaki Ayarlar → *REST API token'ı* →
    *Diğer token'lar*, rol **Filo: izleme ve güncelleme** (yalnızca izleme olarak eklenen bir
    düğüm için **Filo: izleme**);
  - ya da **düğümde oluşturun** (3.5.0 ya da sonrası; yalnızca `https://` — düz HTTP'de parola
    ağda açık metin olarak giderdi, orada bir token yapıştırın): o düğümün **yerel bir admin
    hesabının**
    kullanıcı adı, parolası ve iki adımlı giriş kodu. Bunlar o düğüme bir kez, onaylanan
    sertifikasının koruduğu bağlantı üzerinden gider ve hiçbir yerde saklanmaz; o düğüm
    kutuların istediği kapsamlarla bir token oluşturur (*Güncelleme kurabilir* ile *Filo:
    izleme ve güncelleme*, yoksa *Filo: izleme*, işaretlenmişse **Geçmiş: okuma** — bu düğüm
    o zaman o düğümün [trafik geçmişini](#diğer-düğümler-ve-tüm-geçmiş) de gösterir;
    tek token, birden çok kapsam; adı `fleet-<bu düğümün adı>-<6 onaltılık basamak>`; 3.6.0
    öncesi bir düğüm yalnızca filo kapsamını üretir ve sayfa orada geçmiş için 3.6 gerektiğini
    söyler),
    giriş sınırlarını uygular ve onu denetim kaydına yazar (`api_token_enroll`). Bir dizin
    (LDAP) ya da SSO hesabı token oluşturamaz (bir token, dizinin hesap hakkında söylediğinden
    uzun yaşamamalı): bunun yerine bir token yapıştırın. Düğüm ardından eklenemezse (token'ı
    reddedildi, sertifikası bu arada değişti), sayfa onun oluşturduğu token'ın adını söyler,
    orada iptal etmek için; denetim kaydında `fleet_node_add_failed` vardır.

  Düğüm, o token'la `GET /api/v1/info` sorusuna yanıt verince eklenir; denetim kaydında
  `fleet_node_add` vardır. **Kaldır** düğümü ve token'ını burada unutur (token'ı o düğümde de
  iptal edin).
- **Kapsamlı token'lar** (uzak düğümde Ayarlar → *REST API token'ı* → *Diğer token'lar*, bir
  rol olarak): **Filo: izleme** yalnızca `GET /api/v1/info`, `/status`, `/health` ve
  `/updates`'e ulaşır; **Filo: izleme ve güncelleme** ayrıca `POST /api/v1/updates` (şimdi
  kontrol), `/updates/install` ve `/updates/approve`'a. REST API'nin diğer her yolu, CAN akışı
  ve web arayüzü onları reddeder (403). Yalnızca o düğümün **kendisinin doğruladığı** bir
  sürümü kurar ve onaylarlar (GitHub'dan attestation'larıyla ya da GitHub'ınkiyle
  karşılaştırılmış bir klasör ya da web sunucusu sürümü): `approve_unverified` reddedilir (403);
  bir cluster düğümünün kefaletine dayanan, doğrulanamayan ya da GitHub ile karşılaştırılmayan
  bir sürüm reddedilir (409 `not_verified`) — onu o düğümün kendi admin'i kurar ya da onaylar.
  Cluster'ın başka bir düğümünden *Onayla* için de aynısı geçerlidir. Tam bir admin token'ı da
  çalışır, ama sayfa onun
  gerektiğinden çok daha fazla yetki verdiği konusunda uyarır; bir viewer ya da operator
  token'ı yalnızca izler. 3.5.0 öncesi bir düğümde kapsam yoktur: ona bir viewer token'ı
  (yalnızca izleme) ya da bir admin token'ı (izleme ve güncelleme) verin. **Geçmiş: okuma**
  (3.6.0) trafik geçmişinin okuma çağrılarını ekler; bir token'ın birden çok kapsamı olabilir
  (*Kapsamlar (aşağıda işaretleyin)* rolü) ve kapsamları o düğümde yerinde değiştirilir
  (adminince, satırındaki *Kapsamlar…* ile; hiçbir API token'ı değiştiremez): yeni token yok,
  burada yeniden eklemek yok. Tablonun *token:* satırı onları adlandırır.
- **Sertifikalar.** İlk temastan itibaren bu düğüm uzak düğümle yalnızca o zaman onaylanan
  sertifikayı sunduğu sürece konuşur (parmak izi `tls_sha256` olarak tutulur) — self-signed
  bir sertifika olabilir — ya da bu sistemin güvendiği bir CA'nın adresteki sunucu adı için
  verdiği bir sertifikayı. Başka bir sertifika (*Üret*'ten sonra yeni bir self-signed ya da
  aradaki bir saldırgan) daha hiçbir şey, token da gönderilmeden reddedilir: tablo
  *sertifika değişti* der, yeni parmak izini gösterir ve **Bu sertifikayı onayla**'yı sunar
  (önce o düğümün Ayarlar → *Yönetim arayüzü için TLS* bölümüyle karşılaştırın; denetim
  kaydında `fleet_node_certificate`).
- **Düz HTTP** (`http://`) yalnızca **Bu ağa güveniyorum** (`plain_http_trusted`) ile eklenen
  bir düğüm için kullanılır: token'ı bu durumda ağda açık metin olarak gider, yoldaki herkes
  okuyabilir, ve tablo onu *HTTP* olarak işaretler. İşaret olmadan ona hiçbir şey gönderilmez.
  Yapabildiğiniz yerde bunun yerine o düğümde *Yönetim arayüzü için TLS*'i açın.
- **Ne gönderilir.** Yalnızca eklenen adreslere (ve bir taramada taranan aralığa); doğrudan
  bağlantıyla (ortamın vekil sunucusu kullanılmaz); hiçbir yönlendirme izlenmez (gösterdiği
  adresi girin); her yanıt bir sınıra kadar, kısa zaman aşımlarıyla okunur. Token yalnızca
  kendi düğümüne, `Authorization: Bearer` olarak gider.
- **Token'lar `config.json`'da tutulur** (`fleet.nodes[].token`), açık metin olarak: bu düğüm
  onları göndermek zorundadır. Bir daha hiç gösterilmezler, REST API'nin hiçbir yanıtında
  yoktur ve bir yedeğin geri yüklenmesinde, onun hesapları ve kimlik bilgileri de geri
  yüklenmedikçe olduğu gibi kalırlar (cluster anahtarı gibi).

**Ağı tara…** bu yerin kendi ağındaki düğümleri arar: özel, link-local ya da loopback bir
ağın en çok 256 adreslik bir aralığı (bir `/24` ya da IPv6'nın bir `/120`'si; 10.x,
172.16–31.x, 192.168.x, fd00::/8, …; genel bir aralık reddedilir: böyle bir düğümü adresiyle
ekleyin), en çok dört portta (varsayılan 8080, 8443, 443). Her adrese `GET /api/v1/health`
sorulur — token yok, parola yok — önce HTTPS, sonra HTTP ile, kısa zaman aşımlarıyla ve aynı
anda en çok 32 bağlantıyla; ser2netweb olarak yanıt veren her biri protokolü ve sertifikasıyla,
yanında **Ekle** ile listelenir. Yalnızca bir admin başlatınca çalışır, asla kendiliğinden
çalışmaz; log'a ve denetim kaydına yazılır (`fleet_scan`: kim, aralık, portlar). Bir düğüm bir
token verilmeden adını ya da sürümünü söylemez: tablo onları düğüm eklenince gösterir.

**REST** (bir admin token'ı; hiçbir kapsam bunlara ulaşmaz):

- `GET /api/v1/fleet/nodes` (`?fresh=1`: her düğüme şimdi sor) — her düğüm: `key` (işlemlerin
  onu andığı ad: bir düğüm kimliği, uzak düğüm için `fleet:<id>`), `kind` (`self`, `peer`,
  `remote`), `name`, `addr`, `url`, `version`, `status`, `updates`, `ring`, `can` (her işlem:
  `""` ya da neden olmadığı), uzak düğüm için `token` (`role`, `scope`, `scopes`, `history`:
  orada trafik geçmişini okuyabilir, `full`: orada neler yapabildiği — token'ın kendisi asla),
  `tls`, `fingerprint`, `pinned`, `plain_http`;
- `POST /api/v1/fleet/nodes` `{"url", "token", "name", "may_install", "plain_http_trusted",
  "tls_sha256"}` → 201; 409 `tls_unconfirmed` / `tls_mismatch` (`tls_sha256` ile: sunduğu
  sertifika; onu onaylayıp yeniden gönderin; güvenilen bir CA'nın o ad için verdiği bir
  sertifika için gerekmez), `token_refused`, `not_ser2netweb`, `plain_http`, `exists`; 502
  `unreachable`;
- `DELETE /api/v1/fleet/nodes/{id}`; `POST /api/v1/fleet/nodes/{id}/certificate`
  `{"tls_sha256"}` şimdi sunduğu sertifikayı onaylar;
- `POST /api/v1/fleet/actions` `{"action": "refresh" | "check" | "approve" | "install" |
  "rollout", "nodes": [key'ler], "version", "force", "batch", "canary"}` → 202, ardından
  `GET /api/v1/fleet/actions` (her düğümün sonucu; dağıtımınki `GET /api/v1/updates/rollout`
  gibi);
- bir sayfanın eklediği düğümde: `POST /api/v1/fleet/enroll` `{"user", "password", "totp",
  "scope", "label"}` (`application/json`; token'sız) → 201 `{"token", …}`; 401, 403 (admin
  değil), 409 (ad alınmış), 429 (giriş sınırları); 3.6.0 ayrıca `"scopes"` (`"scope"` yerine
  bir liste) alır ve `scopes` ile yanıt verir;
- `GET /api/v1/updates` yanıtının en üstünde her modda `ring` ve `ring_wait_days`,
  `GET /api/v1/info` yanıtında bu düğümün `name`'i, `id`'si ve çağıran token'ın `caller`'ı
  (`role`, `scope`; 3.6.0: `scopes`) vardır. REST API 1.9.0'da `fleet` özelliği vardır; 1.10.0'da
  `history-fleet` (birden çok kapsam, `GET /api/v1/scoped-tokens`, diğer düğümlerin
  geçmişi).

`config.json`'da (yalnızca uzak düğüm varken yazılır; kapsamlı token'lar
`scoped_api_tokens`'ta, yalnızca varken yazılır):

```json
"fleet": {"nodes": [{"id": "3f1c2a9d8e7b6a50", "name": "line-7",
                     "url": "https://192.168.10.7:8080", "token": "s2n_…",
                     "tls_sha256": "<64 onaltılık basamak>", "plain_http_trusted": false,
                     "may_install": true}]}
```

3.5.0 öncesi bir sürüm `fleet` ve `scoped_api_tokens`'ı açılışta bilinmeyen anahtarlar olarak
not eder (Ayarlar sayfası onları listeler), kullanmaz ve `config.json`'u kaydederken dışarıda
bırakır: sayfasında uzak düğüm yoktur ve kapsamlı token'lar orada çalışmaz olur (kapsamlarından
fazlasıyla asla çalışmazlar); `backups/` 3.5 dosyasını tutar, yeniden yükselttikten sonra geri
yüklemek için.

### Linux binary'si: güncelleyici

`ser2netweb-install.sh` ile kurulan binary'de ser2netweb yetkisiz bir kullanıcıyla çalışır,
programı `/usr/local/bin/ser2netweb` ise root'undur: yeni sürümü yerine root'un ayrı bir
servisi koyar. Betik bunun için iki unit kurar. `ser2netweb-update.path`, ser2netweb'in
isteğini (veri klasöründeki `updates/request.json`) görür ve `ser2netweb-update.service`'i
başlatır; bu servis kurulu binary'yi root olarak, bir sandbox içinde bir kez çalıştırır.
Servis hesabına ait olan veri klasöründeki hiçbir şeye güvenmez: sürümün manifestosunu,
sağlama toplamlarını ve onaylarını (manifestonun ve binary'nin; ikisi de şart) GitHub'a
kendisi sorar, yalnızca kurulu olandan daha yeni bir sürümü kurar, hazırlanan dosyayı
kopyalarken SHA-256'sını kontrol eder, `ser2netweb`'i (çalışıyorsa `ser2netweb-helper`'ı da)
yeniden başlatır ve yeni sürümün raporunu iki dakika bekler; rapor gelmezse önceki binary'yi
geri koyup yeniden başlatır. Her adım `journalctl -u ser2netweb-update` ile görülür.

- **Neyi kabul eder:** GitHub'ı ve root'a ait `/etc/ser2netweb/update-trust.json` dosyasında
  yazanları (sahibi root olmalı, başkası yazamamalı; dosya yoksa yalnızca GitHub).
  `sudo sh ser2netweb-install.sh --update-source /mnt/updates/ser2netweb` (bir klasör ya da
  `https://` adresi; birden çok kez verilebilir) dosyayı yazar:
  ```json
  {"format": 1, "require_github_match": true,
   "sources": [{"kind": "github"}, {"kind": "folder", "path": "/mnt/updates/ser2netweb"}]}
  ```
  Klasör ya da web sunucusu GitHub'daki aynı sürümle karşılaştırılır. İnternet erişimi
  olmayan bir ağda `"require_github_match": false` yapın: o zaman güvenilecek tek şey
  klasördür; bu yüzden root'a ait olmalıdır (ser2netweb hesabının olmamalı, herkes
  yazamamalı), web sunucusu da `https://` olmalıdır.
- **Önceki binary** bir sonraki başarılı güncellemeye kadar
  `/usr/local/bin/ser2netweb.previous` olarak kalır. Elle geri dönmek için:
  `sudo install -m 0755 /usr/local/bin/ser2netweb.previous /usr/local/bin/ser2netweb &&
  sudo systemctl restart ser2netweb` (helper çalışıyorsa:
  `sudo systemctl try-restart ser2netweb-helper`).
- **Yarıda kalırsa:** güncelleyici binary'yi değiştirdiği andan güncelleme bitene kadar
  yanında root'a ait bir not tutar (`/usr/local/bin/.ser2netweb.update`). Arada öldürülürse
  ya da makine kapanırsa `ser2netweb-update.path` onu bu not için hemen ya da bir sonraki
  açılışta yeniden başlatır; o çalışma her şeyden önce güncellemeyi bitirir: yeni sürümün
  raporuna göre (rapor yoksa ser2netweb'i yeniden başlatıp kendi kontrolünü yeniden ister)
  yeni binary'yi tutar ya da öncekini geri koyar; henüz değiştirilmemiş bir binary olduğu
  gibi kalır. Yeni binary burada hiç çalışamıyorsa unit bunu önceki binary'ye
  (`ser2netweb.previous`) bitirtir, o da kendini geri koyar ve başka bir şey yapmaz (bir
  istek kurulu binary'yi bekler; başka bir güncelleme güncelleyicinin kilidini tutarken de
  yapmaz). Bunu `ser2netweb-install.sh`
  3.4.0 ve sonrasının unit'leri yapar (bunun için sürümün betiğini bir kez daha çalıştırın);
  daha eskileriyle güncelleyici bunu bir sonraki güncellemede bitirir. O arada başka bir güncelleme istenmişse yeni binary hiç kontrol
  edilmemiş demektir: yalnızca o güncellemeyi yeni sürümün kendisi istediyse (yani çalıştıysa)
  tutulur, aksi halde önceki geri konur, ser2netweb yeniden başlatılır ve o güncelleme
  ardından gelir. `ser2netweb-install.sh` süren bir güncellemeyi bekler (güncelleyicinin
  kilidini, `/usr/local/bin/.ser2netweb.lock`, alır) ve böyle bir notu siler: kurduğu binary o
  güncellemenin yerini alır.
- **Proxy:** `sudo systemctl edit ser2netweb-update`, ardından `[Service]` ve
  `Environment=HTTPS_PROXY=http://proxy.example:3128`.
- **Kapatmak:** `sudo systemctl disable --now ser2netweb-update.path` (yeniden açmak:
  `enable --now`) ya da betiğin `--no-self-update` seçeneği. Güncellemeler o zaman eskisi
  gibi betikle yapılır.

---

## Yapılandırma & durum dosyaları

Tüm durum **veri dizininde** (varsayılan `data/`; `--data-dir`, `--config` verilirse config
dosyasının klasörü). Veri dizini yalnızca sahibe açık kilitlenir (POSIX `0700`; Windows'ta
`icacls` ile sahip/SYSTEM/Administrators), böylece içindeki dosyalar başka kullanıcılarca
okunamaz; Linux/macOS'ta sunucunun oluşturduğu dosyalar da yalnızca sahibine açıktır. Bu,
ser2netweb'in oluşturduğu ya da içinde yalnızca kendi dosyaları (aşağıdakiler) bulunan bir klasör
için geçerlidir: içinde başka dosyalar olan bir klasörün (`--config /etc/ser2netweb.json`, bir ev
dizini) izinlerine dokunulmaz, yalnızca config dosyası (ve `backups/`, `logs/`, `traces/`)
gizli tutulur ve başka hesaplar klasörü kullanabiliyorsa açılış log'u uyarır — ser2netweb'e kendi
klasörünü verin:
- `config.json` — admin IP, parola hash'leri, tüm eşlemeler (atomik yazım) ve ser2netweb'in
  kendisinin kullanması gereken gizli değerler, açık metin olarak (aşağıda *Gizli değerler*).
- `backups/` — her değişikliğin yazdığı `config.json` ve henüz saklanmamışsa yerini aldığı
  hâli (son 50 ve bunların yanında bir adminin [Değişiklik geçmişi](#değişiklik-geçmişi)'nde
  koruduğu en fazla 10 sürüm): en yeni yedek her zaman güncel `config.json`'dur. Bir eşlemeyi başlatmak ya
  da durdurmak yeni bir yedek eklemez, en yeni yedeği günceller; böylece gerçek
  değişikliklerin yedekleri listeden itilmez. Saat geri alınsa da yeni yedeğin adı en üstte
  sıralanır (en yeni yedeğin zamanını ve bir sonraki numarayı alır; listede gerçek kayıt
  zamanı da gösterilir). Liste her yedeği hangi
  sürümün yazdığını gösterir. Ayarlar → *Yapılandırma yedekleri*'nden indirilir ya da geri
  yüklenir. Geri yükleme önce giriş ve
  erişim için neyin değişeceğini gösterir, sonra eşlemeleri ve ayarları geri getirir;
  kullanıcı hesapları ve parolaları, REST API token'ları (hesapların kendi token'ları ve
  bunların açık olup olmadığı da) ve cluster anahtarı, onları da geri yüklemek için kutu
  işaretlenmedikçe olduğu gibi kalır (işaretlenirse diğer herkesin oturumu da kapanır). *Yalnızca eşlemeleri* (ve CAN hatlarını, eşlemelerinin önyükleyicilerini de gizli alanları olmadan) içe aktarma önizlemesinden geçer. Geri yükleme,
  `config.json`'un yeniden yüklenmesi gibi uygulanır (aşağıya bakın): değiştirmediği
  eşlemeler istemcileriyle çalışmayı sürdürür, yönetim arayüzü TLS ayarı hemen kullanılır
  (yüklenemeyen dosyalar geri yüklemeyi reddettirir), yönetim arayüzü adresi bir sonraki
  açılışta geçerli olur. Geri yükleme de geri alınabilir; indirilen yedekte oturum anahtarı
  yer almaz. Liste her yedeğin
  hesaplarını gösterir ve korunanları işaretler; admin orada tek bir yedeği ya da hepsini
  silebilir (korunan birini değil: önce değişiklik geçmişinde *Korumayı kaldır*; *Tüm
  yedekleri sil* korunanları bırakır). Bir kullanıcıyı
  silmek, hesabı (parola hash'iyle) daha önce alınmış yedeklerde bırakır — hesaplarıyla
  birlikte geri yükleme onu geri getirir —, bu yüzden *Yedeklerden çıkar* artık olmayan bir
  hesabı onu içeren her yedekten çıkarır (yedeklerin geri kalanı olduğu gibi kalır). Hepsi
  denetim kaydına yazılır. Yedekler [değişiklik geçmişinin](#değişiklik-geçmişi) sürümleridir;
  orada karşılaştırılır ve birinden bir eşleme ya da CAN hattı geri yüklenir (operatörler
  de, gizli bilgiler olmadan); `config.json`'un yeniden yüklenmesi uyguladığı dosyayı da
  oraya saklar. `backups/authors.json` her yedeği kimin yazdığını (hesap, yol, adres, zaman)
  değişiklik geçmişi için not eder; bir kayıt yedeğiyle birlikte gider (silinince ya da
  *Saklama süresi* ile budanınca), *Yedeklerden çıkar* bir hesabın kayıtlarını da çıkarır,
  3.6.0'dan önceki bir sürüm dosyayı olduğu gibi bırakır ([kişisel veriler](../PRIVACY.md)).
  `backups/kept.json` kalıcı olarak korunan sürümleri (not, onları kimin ne zaman koruduğu)
  sayar; 3.9.0'dan önceki bir sürüm dosyayı olduğu gibi bırakır.
- `all.log` — global etkinlik (boyutla döner): `/status`, `/health`, `/ports`, `/metrics` ve
  `/openapi.json`'ın başarılı sorguları dışında her REST API isteği de, token'ın adıyla;
  web sunucusunun ve diğer kütüphanelerin uyarı ve hataları da (yönetim arayüzünün
  kullanamadığı bir adres, çözemediği bir istek, başarısız bir isteğin traceback'i; her mesaj
  dakikada en fazla bir kez). Windows'ta başka bir program onu açık tuttuğu için
  döndürülemezse yazmaya devam edilir ve sonra döndürülür, eski dosyaları korunur. Windows
  servisi ayrıca `service.log`'a (Python'un kendi bildirdikleri, ör. bir çökme; önceki
  açılışınki `service.log.1` olarak kalır) yazar ve bir hatayla durduğunda Uygulama olay
  günlüğüne bir kayıt ekler;
  `audit.log` — girişler ve başarısız girişler, config değişiklikleri, konsol / hex görünümü
  açılışları, cihaza yazan konsollar, trace indirmeleri, eşleme ve denetim kaydı dışa
  aktarmaları ve reddedilen REST API token'ları: kim/nereden/ne (döner). Ayarlar → *Audit
  log*'da aranabilir (panodaki gibi büyük/küçük harfe ve aksanlara bakılmaz), CSV (UTF-8,
  virgüllü, betikler için) ya da *Excel için CSV* (sekmeli UTF-16: bölge ayarları ne olursa
  olsun Excel'de çift tıklayınca Türkçe harfler ve sütunlar bozulmadan açılır) olarak
  indirilebilir. `all.log`'un her satırı stdout'a da
  yazılır; systemd'nin journal'ı ya da Docker'ın container log'u bunları kendi saklama
  süreleriyle tutar. `SER2NETWEB_LOG_STDOUT=off` satırları yalnızca `all.log`'da tutar.
  `all.log` her web arayüzü sayfası ve değişikliği için istemcinin IP adresiyle bir satır
  yazar: Ayarlar → *Denetim kaydı* → *all.log'daki web arayüzü istekleri* yalnızca
  değişiklikleri ve reddedilen istekleri ya da hiçbirini yazdırabilir (girişler ve denetim
  kayıtları her durumda yazılır).
- **Saklama süresi.** Varsayılan olarak log'lar, kayıtlar ne kadar eski olursa olsun yalnızca
  boyut sınırlarına göre tutulur (all.log 10 MB × 6 dosya, audit.log 5 MB × 2, en yeni 50
  yedek; eşleme log'u 15 gün). Log'larda IP adresleri, kullanıcı adları ve ham seri veri
  bulunduğundan Ayarlar → *Saklama süresi*'nden (adminler) bir süre belirlenebilir: o zaman
  all.log ve audit.log, ilk kayıtları bu gün sayısının beşte biri kadar eskiyince yeni bir
  dosyaya geçer ve ilk kaydı daha eski olan dosyayı siler — bundan eski hiçbir kayıt
  kalmaz, boyutlar izin verdikçe sürenin en az beşte dördü kalır (audit.log o zaman en fazla
  6 dosya tutar) — eşleme log'ları 15 günlerinin en fazla bu kadarını tutar ve daha eski bir
  zamanla adlandırılmış yapılandırma yedekleri silinir, en yeni 5 yedek ve [Değişiklik
  geçmişi](#değişiklik-geçmişi)'nde korunan sürümler hiçbir zaman.
  Süre kaydedilince hemen (eşleme log'ları bir sonraki saatlik kontrolde), sonra her saat
  kontrol edilir; ser2netweb çalışırken ileri alınan bir saat hiçbir şeyi
  erken sildirmez (yaşlar açılıştaki saatle çalışılan süreden hesaplanır). 2.9 öncesinden
  bir yedeği geri yüklemek süreyi 0'a (kapalı) döndürür. Her log satırının standart
  çıktıdaki kopyasını onu toplayan tutar: Docker'da `docker-compose.yml`'deki `logging:`
  seçenekleri (ya da `local` sürücüsü), systemd günlüğünde `/etc/systemd/journald.conf`
  içindeki `MaxRetentionSec=` / `SystemMaxUse=` bunu sınırlar.
- `logs/<id>.log` — eşleme başına günlük, Geçmiş panelinin **Günlük** sekmesi (saatlik
  bakım: 15 günden eski satırlar silinir, ama Günlük sekmesinin gösterdiği son 1000 satır
  hiçbir zaman; böylece ileri atlayan bir saat
  ya da düzeltilen bir tarih log'u boşaltmaz. Ayarlar → *Saklama süresi*'nde daha kısa bir
  süre belirlenmişse, kaç satır kalırsa kalsın bundan eskisi tutulmaz. 100 MB'ı aşan log
  90 MB'a kısaltılır).
- `traces/<id>-<ad>` — eşlemenin trafik kaydı (trace). Trace dosyaları **yalnızca burada**
  tutulur; boyut sınırına gelince döner (varsayılan 10 MB × 3 eski dosya). v2.7'deki tam
  yollar dosya adına indirgenir ve açılışta log'a yazılır. Yazılamayan bir trace (klasör
  silinmiş, disk dolu, dosya tanıtıcısı kalmamış) durmak yerine bekler: panodaki satır ve
  Dosyaya kayıt sekmesi nedenini gösterir, ser2netweb birkaç saniyede bir yeniden dener (klasörü de
  yeniden oluşturur) ve trace sonra kaç baytın eksik olduğunu yazar. Trace, disk dolmadan
  önce de bekler: veri klasörünün diskinde 256 MB'tan az boş yer kaldığında (daha büyük bir
  diskte diskin %5'i, en fazla 1 GB; her yeni dosyada ve her 8 MB yazıldığında bakılır).
  Bunun %10 fazlası boşalınca kendiliğinden devam eder. *Saklanan eski trace dosyası
  sayısı* düşürülünce fazladan kalan döndürülmüş dosyalar trace başlarken silinir.
  Trace'ler iki yöndeki ham trafiği, kişisel veriler ve cihaza yazılan parolalar dahil,
  olduğu gibi tutar: artık
  gerekmediklerinde Geçmiş → Dosyaya kayıt sekmesinden silin (yazılmakta olan dosya bir sonraki trafikle
  yeniden başlar) ya da Ayarlar → *Saklama süresi* ile belli bir gün sayısı boyunca
  yazılmayanların silinmesini sağlayın (varsayılan olarak kapalı; her saat kontrol edilir;
  aynı panel diskteki boş yeri ve trace'lerin ne zaman beklediğini gösterir, `/metrics`'te
  `ser2net_data_free_bytes` var, *veri diski neredeyse dolu* bildirimi de haber verebilir;
  bir eşlemenin sürekli yazdığı dosya o kadar gün önceki trafiği tuttuğunda yeni bir dosyaya
  geçer, böylece o da son yazılmasından o kadar gün sonra silinir).
  Bir eşleme silinince trace'leri de silinir; değiştirerek içe aktarma (replace) ya da geri yüklemeyle kaldırılan
  eşlemelerinkiler sonraki açılışa kadar kalır (geri alınan bir geri yükleme onları bulur),
  açılış onları siler ve kaç dosya olduğunu log'a yazar.
- `can/<hat kimliği>/`, `logs/can/<hat kimliği>.log`, `traces/can/` — bir CAN hattının kendi
  dosyaları, günlüğü (bir eşlemeninki gibi kırpılır; hat sayfasının **Günlük** sekmesi son
  1000 satırını gösterir) ve trace'leri. Yalnızca bir CAN hattı
  kurulunca oluşurlar; artık olmayan bir hattınkileri sonraki açılış siler ve log'a yazar.
- `tls/` — self-signed üretilirse sertifika/anahtar ve tarayıcıdan yüklenen TLS dosyaları
  (`uploaded-<hash>-cert.pem`, `-key.pem`, `-ca.pem`; göreli `tls/uploaded-…` yollarıyla
  ayarlanır). Göreli bir TLS yolu (yönetim arayüzü,
  bir eşleme ya da onun MQTT bağlantısı: sertifika, anahtar, CA dosyaları; LDAP CA dosyası
  değil) veri klasöründeki bir dosyadır, örneğin
  `tls/cert.pem`; böylece veri klasörü taşınınca da çalışır. Taşımadan ya da başka bir
  makinede geri yüklemeden sonra (yerelden Docker `/data`'ya, başka bir `--data-dir`,
  başka bir host'tan yedek) artık orada olmayan ve bir `tls` klasörünü gösteren mutlak bir
  yol bu veri klasörünün `tls/` klasöründen alınır (açılışta loglanır, config.json yeni
  yolla kaydedilir); taşımadan önceki yedekler ve içe aktarmalar da aynı şekilde ele alınır.
- `setup-code.txt` — ilk kurulumun bir host adıyla yapılması için tek kullanımlık kod; yalnızca
  ilk admin hesabı oluşana kadar durur.
- `cert-notices.json` — hangi *TLS sertifikasının süresi dolmak üzere* bildirimlerinin
  gönderildiği (sertifika dosyası başına: bitiş tarihi ve eşik); böylece yeniden başlatma
  bunları tekrar göndermez. Silinirse bir kez daha gönderilirler.
- `update-state.json` — güncelleme kontrolünün dosyası: sonraki kontrolün zamanı, sonuncusunun
  bulduğu, GitHub'ın ETag'i ve sürümün manifestosu ile `SHA256SUMS`'u, *Yeni ser2netweb
  sürümü* bildiriminin gönderildiği sürümler, en son çalışan sürüm, kurulumu başarısız olan
  sürümler, son kurulumun nasıl bittiği, *Otomatik* mod için bir adminin onayı, döngüsünün
  en son çalıştığı pencere ve son denemesi, güncelleme halkaları için de erken halka
  düğümlerinin son yanıtları ve sürüm başına ne zaman bulunduğu, bir erken halka düğümünün onu
  ilk ne zaman iyi çalıştırdığı ve hangilerinde başarısız olduğu (*Güncelleme halkaları*).
  Yalnızca güncellemeler açıkken ya da komut satırından yapılan bir güncellemeden sonra
  yazılır (bkz. *Güncellemeler*). Silinirse sonraki kontrol, sonraki açılıştan 15 ila 45
  dakika sonra yapılır.
- `history/` — her eşlemenin ve CAN hattının trafik geçmişi (3.6.0,
  [Trafik geçmişi](#trafik-geçmişi)): hat başına bir klasör (`m-<eşleme kimliği>`,
  `c-<hat kimliği>`), içinde segmentleri (`00000001.s2h`, ...) ve `manifest.json`; hattın
  boyutuna kadar tutulur; silinmiş bir hattınki bir admin silene kadar; bir admin panodaki
  bildirimi okuduğunda `notice.json`; her hattın zincir başı saatte bir `anchors.log`'da
  (kendi başına bir hash zinciri, bkz. *Hash zinciri*); her arşiv hedefinin her hattan neyi aldığı (kaldığı yer,
  [Arşiv hedefleri](#arşiv-hedefleri)) `archive.json`'da, her hedefin kaçırdığı kayıtlar (bir
  kez sayılır) `archive-missed.json`'da, onlardan biri için bir dosya
  hazırlanırken `.archive-tmp/`. Veri klasörünün geri kalanı gibi ser2netweb'in hesabına
  özeldir.
- `updates/` — ser2netweb'in kendisinin kurduğu bir sürüm: `staged/<sürüm>/` içinde sürümün bu
  kuruluma ait dosyası, `update-manifest.json`, `SHA256SUMS` ve `staged.json` (neyin
  doğrulandığı, doğrulanamayan bir sürümü kimin onayladığı) bulunur; bir kurulum sürerken
  ayrıca süreçlerinin birbirine verdiği küçük dosyalar (`request.json`, `pending.json`,
  `result.json`, `outcome.json`) ve iki güncellemeyi birbirinden ayıran `update.lock`.
  İndirilmiş tek bir sürüm tutulur; o ve devir dosyaları güncelleme bitince silinir. Güncelleme
  yokken silinirse sürüm, kurulurken yeniden indirilir.
- `jobs/` — konsolun biten işleri (komutlar, diziler, dosya aktarımları): her iş için durumu
  ve sonucu (`<bitiş>-<kimlik>.json`) ile dökümü (`<bitiş>-<kimlik>.transcript.gz`); son 500
  iş ya da 200 MB, en eskiler önce silinir; bir iş çalışırken `running-<kimlik>.json` (geride
  kalan biri sonraki açılışta *yarıda kaldı* olarak listelenir). Elle silinirse işler listeden
  gider.
- `transfers/` — konsoldan bir XMODEM / YMODEM aktarımı için yüklenen dosya, gönderilene
  kadar (sonra, ve her açılışta silinir).
- `bootenv/<eşleme kimliği>/` — [Önyükleyici ortamı](#önyükleyici-ortamı)'nın bir eşlemenin
  kartından aldığı anlık görüntüler (eşleme başına son 100; 3.6.0).
- `config.json`'daki `console_library` (3.6.0) konsolun kayıtlı komutlarını ve dizilerini
  tutar: `shared`, `mappings` (eşleme kimliğine göre) ve `users` (hesaba göre); her biri REST
  API'nin gösterdiği gibi öğelerden oluşan bir liste
  ([Konsol komutları ve diziler](#konsol-komutları-ve-diziler)).
- `sparkplug-bdseq.json` — her Sparkplug B edge node'unun (grup/düğüm) son oturumunun
  `bdSeq`'i; yeniden başlatmadan sonra numara buradan devam eder. Silinirse sonraki
  açılış 0'dan başlar.
- `hang.log` (ve `hang.log.1`) — event loop watchdog'u ser2netweb'i sonlandırdığında bütün
  thread'lerin stack'i (bkz. Servis olarak çalıştırma); `service.log` (ve `.1`) — Windows
  servisinin kendi log'u (yukarıda, `all.log` ile).
- `ser2net.lock` — ser2netweb çalışırken tutulur, böylece ikinci bir ser2netweb aynı veri dizinini
  kullanamaz; `admin-requests/` — `--set-password`, `--sign-out-all` ve `--reload`'un
  isteklerini çalışan ser2netweb'e bıraktığı yer (aşağıya bakın).

**Gizli değerler:** `config.json` LDAP bind parolasını, OIDC client secret'ı, SMTP
parolasını, webhook URL'sini (çoğu zaman içinde bir token vardır), her eşlemenin MQTT broker
parolasını ve MQTT istemci anahtarı parolasını, TLS anahtar parolalarını (bir eşlemenin ve
yönetim arayüzünün), cluster
anahtarını (tüm düğümlerin eşlemelerini okumaya ve değiştirmeye yeter) ve oturum anahtarı
`secret_key`'i (aynı dosyadaki hesaplarla birlikte geçerli bir oturum üretmeye yeter) ve
iki adımlı giriş kullanan her hesabın anahtarını ve *Filo güncellemeleri*'nin uzak
düğümlerinin REST API token'larını (`fleet.nodes[].token`: bu düğüm onları gönderir) açık
metin olarak tutar. Yerel parolalar scrypt hash'i, bu düğümün kendi REST API token'ları da
yalnızca hash'leri olarak saklanır. `backups/` aynı dosyanın önceki kopyalarını tutar (indirilen bir yedekte oturum
anahtarı yoktur), eşleme dışa aktarımı da MQTT parolalarını ve MQTT ile TLS anahtar
parolalarını içerir. Bu
makinede bunları yalnızca ser2netweb'in çalıştığı hesap okuyabilir; her kopyayı — kopyalanan bir
veri klasörünü ya da Docker volume'unu, bir disk ya da VM imajını, indirilen bir yedeği, bir
dışa aktarımı — bir parola kasası gibi koruyun. Böyle bir kopya sızarsa neyin değiştirileceği
[SECURITY.md](../../SECURITY.md)'de (*Saklanan gizli değerler*) yazar.

**Kişisel veriler:** hesap adları (LDAP ya da SSO adı çoğu zaman bir e-posta adresidir), IP
adresleri, girişler ve başarısız girişler `config.json`, `backups/`, `all.log*` (ve onun
journal'daki ya da Docker log'undaki stdout kopyası), `audit.log*` ve `logs/` içinde
kaydedilir. Bildirimler, LDAP, SSO, MQTT ve cluster yalnızca siz kurduğunuzda host dışına
veri gönderir; telemetri yoktur. **[docs/PRIVACY.md](../PRIVACY.md)** neyin nerede ve ne
kadar süre tutulduğunu, kimin görebildiğini, daha az tutan ayarları ve bir erişim talebinin
nasıl yanıtlanacağını, bir kişinin ya da tüm kurulumun nasıl silineceğini anlatır.

`all.log`, stdout, `logs/<id>.log` ve `audit.log`'daki (görüntüleyicisi ve CSV'si dahil)
**saatler** sunucunun yerel saatidir ve UTC farkını da içerir: `2026-11-06 12:00:00+03:00`.
Böylece yaz saati bitince tekrarlanan saat birbirine karışmaz, bir container'ın UTC satırları
da yerel saat sanılmaz. 2.9'dan önce yazılan satırlarda bu fark yoktur; ilk 19 karakter
aynı kaldığından aynı dosyadaki eski ve yeni satırlar (eski sürümlerde de) aynı şekilde
okunur. Trace dosyalarındaki satırlar `YYYY-MM-DD HH:MM:SS` biçiminde, sunucunun yerel
saatiyle kalır (paneller saat dilimini gösterir); yedekler UTC ile adlandırılır, canlı hex
görünümü ise sunucunun zamanlarını tarayıcının saat diliminde gösterir ve hangi dilim
olduğunu yazar. Eski biçimi
düzenli ifadeyle yakalayan bir log toplayıcının saniyeden sonraki isteğe bağlı farkı
(`[+-]HH:MM`) da kabul etmesi gerekir. Docker'da `TZ` verilmedikçe saat dilimi UTC'dir
([`docs/DOCKER.md`](../DOCKER.md)).

Eşleme ID'leri (yukarıdaki `<id>`; REST API'de de kullanılır) 1–64 harf, rakam ya da `_`
içerir ve bir Windows aygıt adı (`con`, `nul`, `com1`, `lpt1` …) olamaz; yeni eşlemeler 12
hex haneli bir ID alır. Başka biçimdeki bir ID (elle düzenlenmiş
ya da içe aktarılmış) config yüklenirken ya da dosya içe aktarılırken değiştirilir; açılış
logu ya da içe aktarma önizlemesi bunu belirtir.

**ser2netweb çalışırken `config.json`'u değiştirmek:** ser2netweb dosyayı açılışta okur, sonra
bellekteki kopyasıyla çalışır. Elle ya da bir araçla (Ansible, kopyalanan bir dosya) yapılan
bir düzenlemeden sonra dosyayı yeniden okutun — yeniden başlatma gerekmez:
`systemctl reload ser2netweb` (bir örnek: `systemctl reload ser2netweb@<ad>`; üç unit'te de
`ExecReload` var) ya da `kill -HUP <pid>` (SIGHUP, Linux/macOS; `docker kill -s HUP ser2netweb`),
aynı `--data-dir` ile `ser2netweb --reload` (binary'nin unit'i için `/var/lib/ser2netweb`, bir örnek
için `/var/lib/ser2netweb/<ad>`; her platformda, Windows servisi ve konteyner için de) ya da Ayarlar → *Yapılandırma yedekleri* →
*config.json'u yeniden yükle*. Dosya bir düzenleme gibi denetlenir: okunamıyor ya da
doğrulanmıyorsa (değişen bir eşlemede yanlış tipte bir değer, aynı portu kullanan iki eşleme,
hiç kullanıcı hesabı olmaması, yüklenemeyen bir TLS çifti, kullanılamayan MQTT TLS dosyaları,
aynı broker'da etkin başka bir eşlemenin kullandığı bir MQTT client ID'si, komut topic'i ya da
Sparkplug B düğümü) hiçbir şey değişmez ve nedeni `all.log`'a yazılır. Diğer değerler açılıştaki
gibi okunur: sayı yerine yazılmış metin dönüştürülür, kullanılamayan bir değer varsayılanını
alır, `all.log`'da bir yükleme notuyla (bkz. REST API: *Bir değer metin olarak da
gönderilebilir*). Aksi halde parça parça uygulanır: ayarları değişmeyen bir eşleme
istemcileriyle çalışmayı sürdürür (çalışması gerekip çalışmayan başlatılır), değişen yeniden
başlar, kaldırılan durur, yeni olan başlar; küme yalnızca ayarları değiştiyse yeniden başlar.
Yönetim arayüzünün ve değişmeyen TLS eşlemelerinin sertifika dosyaları yeni bağlantılar için
yeniden okunur (yenilenen bir sertifika: örn. certbot'un
`--deploy-hook "systemctl reload ser2netweb"` seçeneği). Yönetim arayüzünün adresi ancak bir
sonraki açılışta geçerli olur (log, yanıt ve Ayarlar bunu söyler); `--data-dir` / `--config`
ve ortam değişkenleri de öyle. Terminalde, terminal kapanınca gelen SIGHUP ser2netweb'i yine
(düzgünce) kapatır. Log satırı ve denetim kaydı (`config_reload`) neyin değiştiğini söyler;
uygulanan dosya `backups/`'ta, [değişiklik geçmişinin](#değişiklik-geçmişi) bir sürümü olarak
saklanır.
Yeniden yüklenmeyen bir düzenleme birkaç saniye içinde fark edilir (`all.log`'da bir WARNING,
Ayarlar'da bir uyarı). Bu arada kaydedilen bir değişiklik — arayüzde, bir başlatma ya da
durdurma, bir LDAP/OIDC girişi — reddedilmez, ama kullanılan yapılandırmayı yazar: düzenlenen
dosya önce `backups/`'a alınır; `all.log`, denetim kaydı (`config_outside_edit_replaced`) ve
Ayarlar o yedeğin adını, geri yükleme bağlantısıyla birlikte verir. Bu yüzden başka bir şey
kaydetmeden önce yeniden yükleyin.

**Sıfırdan başlamak:** ser2netweb'i durdurun, sonra veri dizinini (ya da içindeki her şeyi)
silin; üretilmiş sertifikayı yeniden kullanmak için `tls/`'i bırakın. Yalnızca `config.json`'u
silmek hesapları, ayarları ve eşlemeleri sıfırlar, ama `audit.log` (ve döndürülmüş kopyaları),
dönmüş `all.log.1`–`.5` ve `backups/` kalır (artık olmayan eşlemelerin log'ları ve
trace'leri bir sonraki açılışta silinir); ilk kurulumu sonra kim tamamlarsa o denetim kaydını — önceki kullanıcıların
adlarını, adreslerini ve başarısız girişlerini — ve önceki hesapları ve gizli değerleri
içeren o yedekleri Ayarlar'da görür. Bunu ser2netweb çalışırken yapmayın: bir sonraki kayıt,
bellekteki yapılandırmayı hesaplarla birlikte `config.json`'a geri yazar. Veri dizini
dışındaki kopyalar da kalır: journal (`journalctl -u ser2netweb`), Docker'ın container log'u
(`docker compose down -v` onu `/data` volume'uyla birlikte siler, bkz.
[docs/DOCKER.md](../DOCKER.md)) ve bildirimlerin gönderdiği mesajlar. Parola unutulduysa
bunun yerine `--set-password` kullanın (bkz. Güvenlik): başka hiçbir şey kaybolmaz.
`admin-requests/` yalnızca komut satırından gelen bir isteği, çalışan örnek alana kadar tutar.

**Eski bir sürüme dönmek:** önce servisi durdurup veri klasörünü kopyalayın. Bir sürüm,
bilmediği ayarları ilk kaydında atar — 2.7.x bunu Docker'da hemen yapar (`SER2NETWEB_BIND_IP`
ile her açılışta kaydeder) — ve 2.7.x yedek tutmaz; Modbus coil / discrete input
noktalarını (fn 1/2) da reddeder, bu yüzden bunları içeren bir config orada açılmaz.
2.9.0'dan beri en yeni yedek her zaman güncel `config.json`'dur; böylece eski bir sürüm onu
değiştirdikten sonra da yeni dosya `backups/`'ta durur: yeniden yükselttikten sonra Ayarlar →
*Yapılandırma yedekleri*'nden geri yükleyin. Daha yeni bir sürümün yazdığı (`written_by`) ya
da bu sürümün bilmediği ayarları içeren bir `config.json`, açılışta ve o sayfada bildirilir.
3.5'ten 3.4'e ya da daha eskiye: güncelleme halkasının ayarları (`updates.ring`,
`ring_wait_days`), *Filo güncellemeleri*'nin uzak düğümleri (`fleet`) ve kapsamlı token'lar
(`scoped_api_tokens`) bilinmeyen olarak bildirilir ve ilk kayıtta dışarıda bırakılır; bu
token'lar orada çalışmaz olur. 3.6'dan 3.5'e ya da daha eskiye: konsolun kayıtlı komutları ve
dizileri (`console_library`) bilinmeyen olarak bildirilir ve ilk kayıtta dışarıda bırakılır
(yedek onları tutar). 3.8'den 3.7'ye: eşlemelerin önyükleyici ayarları (`bootenv.boards`) ilk
kayıtta dışarıda bırakılır ve 3.7 eskisi gibi profillerin kendi ayarlarıyla çalışır — 3.8'de
değiştirilenler orada yoktur ([Önyükleyici ortamı](#önyükleyici-ortamı) içinde *3.8.0'a
yükseltmek*). 3.9'dan 3.8'e ya da daha eskiye: Değişiklik geçmişi'nde korunan sürümlerin
işaretleri (`backups/kept.json`) yok sayılır; eski sürüm korunan bir sürümü de diğerleri gibi
budar (en yeni 50'nin ötesinde, *Saklama süresi* ile) ve *Tüm yedekleri sil* onu siler:
gerekenleri önce `backups/` dışına kopyalayın. Dosya olduğu gibi kalır: 3.9'a dönünce hâlâ
orada olan sürümlerin işaretleri yeniden geçerli olur. Bu sürümün systemd unit'leriyle 2.9.0'dan önceki bir sürüm `systemctl reload`'da kapanır
(SIGHUP'ı durdurma sayardı) ve systemd onu durmuş bırakır: eski sürümün unit'ini geri koyun
ve böyle bir sürümün hiç yanıtlamadığı `notify.conf` drop-in'ini kaldırın.

**Bir kurulumu kopyalamak** (disk ya da VM imajı, kopyalanan veri klasörü ya da Docker
volume'u): `config.json` düğümün kimliğini tutar — cluster ID'sini (`instance_id`) ve
oturumları imzalayan anahtarı (`secret_key`). Kopyalar cluster'da birbirini gizler ve
birinde açılan oturum diğerinde de geçerli olur. İmajı almadan önce bu iki girdiyi
`config.json`'dan silin (bir sonraki açılışta yenileri üretilir). Zaten çalışan kopyalar
log'da, filo görünümünde ve Ayarlar → LAN cluster'da bildirilir; orada *Bu düğüme yeni bir
kimlik ver* kopyalardan birine yeni bir ID ve oturum anahtarı verir (o düğümde oturum açmış
herkesin oturumu kapanır).

**Oturum süresi:** Ayarlar → *Web arayüzü erişimi* → *Oturum süresi (dakika)* (varsayılan 8 saat).
Oturum sona erdiğinde pano eski durumları göstermeye devam etmek yerine bunu söyler (sayfayı
yeniden yüklemez, açık bir form değişikliklerini korur; kaydedilmemiş değişiklik varken
bağlantı girişi yeni sekmede açar) ve yeniden giriş yapınca bulunduğunuz sayfaya dönülür.
Bir işlemin ne yaptığı ya da neden başarısız olduğu (sunucunun verdiği nedenle) pencerenin
altında görünür; yenilemeleri başarısız olan panel *güncel değil* diye işaretlenir. Eşleme
formu kaydedilmemiş değişiklikleri atmadan önce sorar. Konsolda **Shift+Tab** klavye odağını
konsoldan çıkarır (Tab cihaza gider).
**İçe aktarma:** önce önizleme gösterilir; *birleştir* (aynı adlı eşlemeleri güncelle,
yenileri ekle) ya da *Değiştir* seçilir. Daha eski bir sürümün dışa aktarımında
olmayan ayarlar (ör. 2.7'nin Modbus noktalarında `writable`, trace rotasyonu, Sparkplug B)
önizlemede adlarıyla gösterilir; birleştirmede mevcut değerlerini korur, *Değiştir*
ile varsayılanları alır. 2.7 betiklerinin tek adımlı içe aktarması (`step=preview` olmadan
gelen POST) JSON dosyasıyla yine bütün eşlemeleri değiştirir; klasik ser2net dosyası
yalnızca önizlemeyle alınır.
**Dışa aktarma** eşlemeleri UTF-8 bir JSON dosyası olarak verir (Türkçe adlar ve topic'ler
kaçışsız, `config.json` gibi); içe aktarma onu (ve eski sürümlerin kaçışlı dosyalarını) okur.
**Önyükleyiciler eşlemeleriyle birlikte taşınır** (3.9.0): dışa aktarma, dışa aktarılan her
eşlemenin önyükleyici ayarlarını (eşleme → **Düzenle** → **Önyükleyici**) ve varsayılan
ortamını, bunların adını verdiği profillerle birlikte de içerir; bunlar `config.json`'dakiyle
aynı biçimde bir `bootenv` anahtarındadır (`boards`, `mappings`, `profiles`; bir profil
yalnızca bir uygulamanın yazdıklarıyla: değişkenleri, parametreleri, yazma yöntemi, RAM
adresi, korunan ve geçici değişkenleri, saveenv, yeniden başlatma denetimi). Önyükleyicinin
gizli alanlarını — otomatik açılışı durduran metin, Linux oturum parolası, sıfırlama
webhook'larının URL'leri ve başlık satırı — asla içermez: bir kartın `credentials`'ı yalnızca
belirlenmiş olanlar için `********` der, fazlasını değil. Hiç önyükleyicisi olmayan bir düğüm
3.8'in verdiğini verir. Bir yöneticinin içe aktarması — böyle bir dışa aktarmanın, bir
`config.json`'un ya da bir yedeğin *Yalnızca eşlemeleri*'nin — onları içe aktarmanın her
eşlemeye verdiği id ile getirir (ada göre birleştirme mevcut id'yi korur). **Önyükleyicilerden
söz eden** bir dosya — `bootenv` bölümü olan bir dışa aktarma, 3.8.0 ya da sonrasının yazdığı
bir `config.json` ya da yedek — olduğu gibi alınır: eşlemelerinin her biri dosyanın onun için
içerdiği kartı ve varsayılan ortamı alır, içermediği yerde *yok* olur; [değişiklik
geçmişindeki](#değişiklik-geçmişi) *O hâline geri yükle* de böyle yapar. Önyükleyicilerden
**hiç söz etmeyen** bir dosya — eski bir sürümün ya da önyükleyicisi olmayan eşlemelerin dışa
aktarması — her eşlemenin kendisininkini bırakır; 3.8.0'dan önce yazılmış bir `config.json`,
3.8.0'a yükseltmenin ondan yapacağı kartları getirir (yükseltmenin kart yapmadığı bir
eşlemede eşlemenin kendisininki kalır). Bu düğümün 3.8.0'dan önce yazılmış bir yedeği
(*Yalnızca eşlemeleri* ve bütün geri yükleme) değişiklik geçmişinin okuduğu gibi okunur:
yükseltmenin o zaman yaptığı kartlar, veri klasöründe şimdi bulunanlara göre değil o
yükseltmenin kendi kaydına göre gelir, diğerleri *yok* olur; o kayıt şu an okunamıyorsa geri
yükleme reddedilir (yeniden deneyin). Önizlemenin satırları hangisinin geçerli olduğunu
söyler. **Gizli alanlar asla dosyadan gelmez:** yerinde güncellenen bir eşleme kendi gizli
alanlarını korur, yeni bir eşlemede hiç yoktur — önizleme doldurulacakların adını verir ve
URL'leri olmayan bir webhook sıfırlaması, bir Kopya'nınki gibi *yok* olur. Dosyanın burada
kullanılamayan bir parçası (başka bir sürümün alanını taşıyan bir kart, o zaman adını verdiği
profile uymayan — onun parametresi olmayan bir değer, eşlemenin sonunda sahip olacağı kartın
öteki önyükleyici türü — ya da profili ikisinde de olmayan bir varsayılan ortam) nedeniyle
birlikte dışarıda bırakılır ve eşlemenin o parçası olduğu gibi kalır; gerisi gelir. Dosyanın
getirdiği bir profil, o adda bir profil yoksa ve içe aktarılan bir varsayılan ortam onun adını
veriyorsa eklenir (tutulabilecek 200 profile kadar); o adda bir profil, içeriği farklı olsa da
olduğu gibi kalır (satır bunu söyler) ve varsayılan ortamlar onu kullanır. Bu ayarlar hemen,
içe aktarmanın kendi kaydında kaydedilir (canlı ayar değildirler); bir operatörün içe
aktarması onları olduğu gibi bırakır ve önizlemesi bunu söyler. Önizleme her eşlemenin içe
aktarmadan sonraki önyükleyicisini (türünü ve varsayılan ortamının profilini) ve güncellediği
bir eşlemede neyin değiştiğini gösterir — yalnızca önyükleyicisi farklı olan bir eşleme
güncellenmiş sayılır; bu sürümün kabul etmediği bir kart düzenli ifadesi önizlemeye (ve bir
REST deneme çalıştırmasına) içe aktarmanın uygulanamayacağını söyletir. 3.9.0'dan önceki
sürümler de böyle bir dosyayı içe aktarır: `bootenv` anahtarını yok sayar, eşlemelerini ve
CAN hatlarını eskisi gibi alır.

---

## Test

Birleşik test koşucusu — taşınabilir (donanımsız, socat'sız) takım her işletim
sisteminde çalışır:
```bash
python3 tests/run_all.py            # taşınabilir takım (Windows + Linux)
python3 tests/run_all.py --socat    # + socat tabanlı veri-yolu testleri (Linux)
python3 tests/run_all.py -v         # geçen testlerin çıktısını da göster
python3 tests/run_all.py -j 4       # aynı anda 4 dosya (-j auto: CPU başına bir); makineyi
                                    # yalnız isteyen dosyalar sonda tek başına çalışır
```
socat (Linux) ile sanal seri portlar kullanılır; donanım gerekmez, tek dosyalar doğrudan da
çalışır (`python3 tests/web/test_rest_api.py`). Tarayıcıdaki yerleşim testi, yarı-açık TCP testi,
standalone binary testi, CI'ın neleri koştuğu ve geliştirme ortamı:
[CONTRIBUTING.md](../../CONTRIBUTING.md).

---

## Lisans

ser2netweb **çift lisanslıdır**:

- **Açık kaynak — [GNU AGPL-3.0](../../LICENSE):** kullanmak, incelemek, değiştirmek ve paylaşmak serbesttir. Dağıtırsan ya da değiştirilmiş bir sürümü ağ servisi olarak çalıştırırsan, tüm kaynak kodunu AGPL-3.0 ile sunman gerekir.
- **Ticari lisans:** AGPL-3.0 yükümlülükleri olmadan kapalı kaynak ürün, cihaz ya da SaaS için — bkz. [COMMERCIAL_LICENSE.md](../../COMMERCIAL_LICENSE.md) veya **mail@haliskilic.com.tr**.

Birlikte gelen üçüncü-taraf bileşenler kendi lisanslarını korur — bkz. [`THIRD-PARTY-NOTICES.md`](../../THIRD-PARTY-NOTICES.md);
binary'deki tam metinler: `ser2netweb --licenses`. LGPL lisanslı ldap3 binary'de kaynak
dosyaları olarak durur; `SER2NETWEB_LIB_OVERRIDE=<klasör>` ile başka bir sürümü yüklenebilir.
Güvenlik açığı bildirimi: [SECURITY.md](../../SECURITY.md).

Web arayüzünün her sayfası lisansla ve bir **Kaynak kodu** bağlantısıyla biter (giriş
yapılmışsa sürümle ve **Lisanslar** sayfasıyla da: bu kopyanın taşıdığı lisans metinleri —
LICENSE, NOTICE, ticari lisans ve üçüncü taraf bildirimleri, bir binary'de ise onun
`THIRD-PARTY-LICENSES.txt`'i). Başkalarının ağ üzerinden kullandığı değiştirilmiş bir sürüm
onlara kendi kaynak kodunu sunmalıdır (AGPL-3.0 13. madde): bağlantıyı `SER2NETWEB_SOURCE_URL`
ile ona yöneltin (`https://git.example.com/bizim-ser2netweb`; http(s) adresi olmayan bir değer
kullanılmaz, açılışta uyarı verilir).

Katkılar memnuniyetle karşılanır! İlk pull request'inde tek seferlik bir [Katkıcı Lisans Sözleşmesi (CLA)](https://gist.github.com/haliskilic/7a7fdcd355f54d1db6943959d7b76823) imzalaman istenir; katkının telif hakkı sende kalır.

Telif © 2026 Halis KILIÇ.
