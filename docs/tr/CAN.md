**🌐 [Türkçe](CAN.md) · [English](../CAN.md)**

# CAN hatları: ayrıntılı rehber

CAN hatlarının tam rehberi; rehberdeki [CAN hatlarına genel bakış](kilavuz/can.md) kısa
turdur.

ser2netweb'de bir **CAN hattı**, ser2netweb'i çalıştıran bilgisayara takılı, ser2netweb'in
açıp ağda paylaştığı bir USB-CAN adaptörüdür (bir Kvaser Leaf v3, herhangi bir SocketCAN
adaptörü ya da python-can'in tanıdığı bir adaptör): web arayüzünde canlı trace, kimlikler,
gönderme ve hat ayarlarıyla bir sayfa; betikler için bir REST API ve canlı akış; geliştirici
PC'leri için `ser2netweb-can` istemcisi (bir python-can arayüzü, yerel bir `vcan`'e ya da
Kvaser sanal kanalına köprü, Wireshark); mevcut araçlar için standart ağ protokolleri
(socketcand, SLCAN, cannelloni, pcapng); ya da her seferinde tek bir PC'ye, USB/IP üzerinden
adaptörün kendisi.

CAN hatları seri eşlemelerin yanında ayrı bir nesne türüdür: kendi listeleri (`config.json`
içinde `can_buses`), kendi sayfaları (üst çubukta **CAN**) ve kendi API'leri (`/api/v1/can`)
vardır. Bir yönetici kurana kadar her şey kapalıdır: varsayılan olarak hiç hat yoktur, bir
hattın ağ servisleri açılana kadar kapalıdır ve gönderme açılana kadar kapalıdır.

![Bir CAN hattının sayfası: başlık ve canlı trace](../screenshots/tr/can-02-trace.png)

- [Bir hat ne yapar](#bir-hat-ne-yapar)
- [Gereklilikler](#gereklilikler)
- [Hat kurulumu](#hat-kurulumu)
- [Linux'ta bit hızı](#linuxta-bit-hızı)
- [Sayfalar](#sayfalar)
- [Geliştirici PC'lerinden: paylaşımlı ve özel mod](#geliştirici-pclerinden-paylaşımlı-ve-özel-mod)
- [Erişim token'ları](#erişim-tokenları)
- [İstemci tarifleri](#istemci-tarifleri)
- [Ağ servisleri](#ağ-servisleri)
- [Adaptörü USB/IP ile ödünç verme](#adaptörü-usbip-ile-ödünç-verme)
- [Teşhis, bit zamanlaması ve sürücü testleri](#teşhis-bit-zamanlaması-ve-sürücü-testleri)
- [Sinyaller, rest-bus simülasyonu, alarmlar, MQTT](#sinyaller-rest-bus-simülasyonu-alarmlar-mqtt)
- [Kayıt](#kayıt)
- [Trafik geçmişi](#trafik-geçmişi)
- [REST API, akış protokolü, metrikler](#rest-api-akış-protokolü-metrikler)
- [Sorun giderme](#sorun-giderme)
- [Kvaser Leaf v3 uygulamada](#kvaser-leaf-v3-uygulamada)
- [Donanımda henüz denenmeyenler](#donanımda-henüz-denenmeyenler)

## Bir hat ne yapar

ser2netweb adaptörü bir kez açar ve çerçevelerini izleyen herkese dağıtır: sayfalara, akış
istemcilerine, servislere. Her çerçeve, geldiği anda hat başına bir sıra numarası ve zaman
damgalarını alır (`ts`: çekirdeğin ya da CANlib'in alma zamanı, epoch'tan bu yana
nanosaniye; `hw`: adaptör veriyorsa kendi saati); ikisi de trace'te, akışta, indirmelerde ve
pcapng çıktısında çerçeveyle birlikte kalır. Klasik CAN ve CAN FD, 11 ve 29 bitlik
kimlikler, uzak istekler (remote request), hata çerçeveleri, hata durumu ve sayaçları, hat
yükü ve saniyedeki çerçeve sayısı canlı gösterilir.

ser2netweb üzerinden gönderilen çerçeveler istemci başına bir gönderme kuyruğundan ve
adaptörün içindeki küçük bir çerçeve penceresinden (varsayılan 4) geçer; hattın tahkimi
(arbitration) gibi önce en düşük kimlik seçilir: çerçevesini kimsenin onaylamadığı bir
istemci adaptörü herkes için dolduramaz. Gönderdiği her çerçeveyi doğrulayan bir adaptörde
(SocketCAN, CANlib üzerinden bir Kvaser, python-can'in virtual hattı, benzetilmiş hat) tek
başına gönderen bir istemci (başka hiçbir istemcinin bekleyen çerçevesi yok, hatta periyodik
çerçeve çalışmıyor), hat ilk çerçevelerini onayladıktan sonra bunun yerine bir grup alır:
adaptörün içinde en fazla 8 ms hat süresi (en fazla 32 çerçeve, `tx.burst_ms`); böylece
toplu bir gönderim her yankıyı beklemek yerine hattı meşgul tutar. Başka bir istemcinin
çerçevesi o zaman en fazla adaptörde zaten bulunan bu kadar trafiğin arkasında bekler (daha
düşük kimlikler yine önce gider); bu sırada başlatılan periyodik bir çerçevenin ilk vuruşu en
fazla bir grup kadar gecikebilir, sonraki zamanlaması değişmez; başka bir istemci ya da
periyodik bir çerçeve göndermek istediğinde, bir çerçeve onaylanmadığında (bir hata
çerçevesi) ya da yol takıldığında bir sonraki çerçeveden itibaren yeniden pencere geçerlidir.
Burada bir istemci bir akış bağlantısı, bir hizmet ya da bir REST çağrısıdır: her
`POST …/send` ayrı bir gönderendir, bu yüzden aynı anda iki gönderimi bekleten bir REST
istemcisi grup almaz (bir sonrakini öncekisi bitince gönderin ya da daha büyük bir
`tx.session_queue` ile tek ve daha büyük bir gönderim yapın). Hat onaylamayı bıraktığında en
fazla bir grup adaptörde kalır ve bir düğüm yeniden onayladığında, en uzun bekleme süresini
aşmış olarak gider; **Boşalt** onu bırakır. Diğer python-can arayüzleri gönderdiklerini
doğrulamaz: onlarda eskisi gibi yalnızca pencere geçerlidir. En uzun bekleme süresi (varsayılan 2 sn) içinde
hatta çıkmayan bir çerçeveden vazgeçilir (`expired`) ve 300 ms boyunca hiçbir çerçeveyi
doğrulamamış bir gönderme yolu, çerçevesiyle birlikte herkese **takılı** olarak gösterilir.
Bu sırada alınan çerçeveler kaybolduysa ([Kayıp çerçeveler](#kayıp-çerçeveler)) doğrulama da
onların arasında olabilir: o çerçeve o zaman `failed` (`lost`) olarak biter ve sıradaki gider.
Çerçeve düşürebilen her yer düşürdüklerini sayar ve söyler (başlıktaki **Kayıp**, `lost`
olayları, pcapng'nin düşürme sayıları): kayıp asla sessiz kalmaz.

Hub, kaybolan bir adaptörü kendiliğinden yeniden açar (her 2 saniyede bir bakar): çıkarılıp
yeniden takılan bir USB adaptörü hattın ayarlarıyla geri gelir. Açılan ama kapalı (down)
olan bir arayüze de her 2 saniyede bir bakılır ve günlük bunu bir kez yazar. Adaptör yokken
(elle kapatılmış bir arayüz) onun almadığı çerçeveler, en uzun bekleme sürelerine kadar
kuyruklarında bekler ve adaptör onları yeniden almaya başlayınca gider.

## Gereklilikler

### Linux (SocketCAN)

- **Bir SocketCAN adaptörü**: `ip -details link show` onu `can0`, `can1` … olarak listeler.
  Çekirdeğin sürücüsü yeterlidir; hiçbir Kvaser yazılımı gerekmez.
- **Kvaser Leaf v3** (USB `0bfd:0117`): çekirdeğin `kvaser_usb` sürücüsü onu
  **Linux 6.9**'dan itibaren tanır. Ubuntu 24.04'ün asıl çekirdeği (6.8) çok eskidir: HWE
  çekirdeğini kullanın. Daha eski çekirdekler: Kvaser'in o çekirdek için kendi SocketCAN
  sürücü paketi ya da python-can arka ucuyla (aşağıda) Kvaser'in linuxcan'i (Linux için
  CANlib). linuxcan `kvaser_usb`'yi kara listeye alır: onunla adaptörün `can0`'ı olmaz.
- Çekirdeğin CAN modülleri (`can`, `can_raw`, `can_dev`; Ubuntu'da `kvaser_usb`
  `linux-modules-extra-$(uname -r)` içindedir). ser2netweb'in servis birimleri CAN
  soketlerine izin verir (`RestrictAddressFamilies=… AF_CAN`) ve kendileri hiçbir modül
  yüklemez (`ProtectKernelModules=`): bir adaptörün sürücüsü adaptör takılınca yüklenir;
  sağlık raporu CAN soketlerinin açılamadığını söylerse `can_raw`'ı `sudo modprobe can_raw`
  ile yükleyin (açılışta: `echo can_raw | sudo tee /etc/modules-load.d/can.conf`). 3.2'den
  önce elle kopyalanmış bir birimde `AF_CAN` yoktur: yenisini kopyalayın.
- **Bit hızını değiştirmek** root yetkisi (`CAP_NET_ADMIN`) ister, ser2netweb'de bu yoktur:
  isteğe bağlı root yardımcısı ya da systemd-networkd, bkz.
  [Linux'ta bit hızı](#linuxta-bit-hızı). İkisi de yoksa ser2netweb adaptörü nasıl
  kurulduysa öyle kullanır ve ayarlarını gösterir.
- Snap paketi `sudo snap connect ser2netweb:can-bus` ister; bit hızını değiştiremez (snap'te
  yardımcı yok). Docker: bkz. [Docker](#docker).

### Windows (python-can üzerinden Kvaser CANlib)

- **Kvaser Drivers for Windows** (CANlib), Kvaser'den. ser2netweb adaptörü python-can'in
  `kvaser` arayüzüyle açar (`auto`'nun Windows'taki anlamı olan `pythoncan` arka ucu).
- **python-can**: Windows çalıştırılabilir dosyasının içindedir (dolayısıyla winget, Scoop ve
  Chocolatey'de de); pip kurulumu `ser2netweb[can]` ister.
- Form CANlib kanallarını seri numaralarıyla listeler, sanal olanları ve başka bir programın
  açık tuttuğu kanalları işaretler. Bir Leaf en iyi seri numarasıyla seçilir: bir adaptör
  yeniden takılınca CANlib'in kanal numaraları kayabilir.
- **Aynı kanalda başka bir program** (CanKing, bir CANlib aracı): CANlib birkaç programın
  bir kanalı açmasına izin verir ve bit hızını ve modları yalnızca ilkine verir (*init
  access*); sonrakinin ayarladığı sessizce yok sayılır. ser2netweb o zaman bit hızının ya da
  sadece dinleme modunun uygulanmadığını söyler (bkz.
  [Sorun giderme](#windows-kvaser-kanalı-başka-bir-programda)). Başka bir programın kanalda
  gönderdiği çerçeveler trace'te *başka bir program* tarafından gönderilmiş olarak görünür.
- CANlib üzerinden **sürücü testleri için modlar** (bkz. [Hat kurulumu](#hat-kurulumu)):
  *CAN FD non-ISO* (CANlib kanalda bu modun olduğunu söylüyorsa kanal CANlib'in non-ISO
  modunda açılır), *klasik DLC 9 ile 15 arası* (bir çerçeve DLC'siyle gönderilir; alınan bir
  çerçevenin DLC'si her zaman korunur), klasik CAN'de *üçlü örnekleme* (CANlib'in bit başına
  üç örneği; her bit hızında, CANlib'in 62 ve 83 kbit/s hazır ayarlarında da, çalıştıkları
  62,5 ve 83,333 kbit/s'te; geri okunur: tek örnekte kalan ya da aynı zamanlamayı tek örnekle
  kabul ettiği yerde üç örneği reddeden bir cihaz için bu söylenir ve mod o cihaz için
  grileşir, onu isteyen bir hat da onsuz açılır; başka bir program kanalı hatta (on bus)
  tutarken tek örnek cihaza değil, o programın ayarlarına yorulur) ve sürücüye bırakılmış ya
  da *auto* *verici gecikme dengelemesi*: Kvaser adaptörü gecikmeyi kendisi dengeler ve
  CANlib TDC değeri almaz (verilen bir `tdco` için kullanılmadığı söylenir). CANlib'de
  *loopback*, *presume acknowledgement*, *manual* TDC ya da TDC *off* için bir ayar yoktur:
  bunlar bu nedenle reddedilir, CAN FD'de üçlü örnekleme de; kayıtlı ayarları yine de
  loopback isteyen bir hat onsuz açılır ve hiçbir şey göndermez, çünkü gönderdiği hatta
  giderdi. Diğer python-can arayüzleri (PCAN, Vector, …) bu modların hiçbirini almaz, TDC
  *off*'u bile (python-can hiçbir TDC ayarını iletmez, bu yüzden adaptör kendininkini korur)
  ve onların loopback ile kaydedilmiş bir hattı da hiçbir şey göndermez.
- Adaptörü USB/IP ile ödünç vermek Linux bir sunucu ister; Windows bir sunucuda adaptörü
  [usbipd-win](https://github.com/dorssel/usbipd-win) ile elle paylaşın.

python-can üzerinden diğer adaptörler (PCAN, Vector, IXXAT, gs_usb, SLCAN seri adaptörleri …)
python-can'in onları desteklediği her sistemde çalışır; sadece dinleme yalnızca kendi sessiz
(silent) modu olan arayüzlerde çalışır (diğerlerinde hat *Hatta katıl* ile çalışmalıdır).
Listeden seçilen bir Vector, IXXAT ya da neoVI cihazı seri numarasıyla (IXXAT: donanım
kimliğiyle) açılır; böylece birden fazlası takılıyken doğru olan açılır. Bir SLCAN adaptörü
CAN FD'yi 2 ya da 5 Mbit/s veri bit hızıyla çalıştırır; CAN FD olmadan açılan bir arayüz bunu
günlükte ve hattın sayfasında söyler. python-can'in arayüzleri arasında hata durumunu, hata
sayaçlarını ve çalıştırdığı ayarları yalnızca Kvaser'in CANlib'i bildirir. **Benzetilmiş hat**
(`sim` arka ucu) donanım istemez ve CAN kurallarına uyar (tahkim, onay, hata sayaçları,
bus-off): sayfaları ve istemcileri denemek için iyidir.

### İsteğe bağlı paketler

| Paket | Ne için | Zaten içinde olduğu yerler |
|---|---|---|
| python-can | Linux sürücüsü olmayan adaptörler: Windows'ta Kvaser (CANlib), PCAN, Vector, …; Vector BLF dosyaları yazmak (okumak için gerekmez) | standalone çalıştırılabilir dosyalar (Windows, Linux), `.deb` / `.rpm` ve APT / DNF depoları, winget, Scoop, Chocolatey, AUR'daki `ser2netweb-bin`, snap, Docker imajı |
| cantools | ARXML, KCD ve SYM veritabanları (DBC dosyaları hiçbir şey istemez: ser2netweb onları kendisi okur) | aynı yerler |

pip / pipx: `ser2netweb[can]`, `ser2netweb[dbc]` ya da `ser2netweb[all]` ekstraları. Bir
kaynak checkout'u: `requirements/optional.txt`. Homebrew formülü ve `packaging/` içindeki
dağıtım tarifleri bunları getirmez (SocketCAN adaptörleri ikisini de istemez).
`ser2netweb --about` ikisini de listeler ve eksik olanı kurulumunuza nasıl ekleyeceğinizi
söyler.

## Hat kurulumu

**CAN → CAN hattı ekle** (yöneticiler). Form:

![Bir CAN hattının formu: adaptör ve bit zamanlaması, sürücü testleri için modlar ve TDC ile](../screenshots/tr/can-07-bus-form.png)

Form temel ayarlarla başlar (ad, **Etkin**, adaptör, bit zamanlaması ve *Dinle ya da hatta
katıl*); diğer kısımlar katlanmış bölümlerdir: her birinde içinde ne olduğunu söyleyen bir
satır ve *2 değişiklik* gibi bir etiket vardır, yani ayarlarından kaçının yeni bir hattınkinden
farklı olduğu. *Ödünç* yalnızca bir SocketCAN adaptöründe görünür; tarayıcının geçersiz
bulduğu bir alan kendi bölümünü açar. 1100 px ya da daha geniş bir ekranda formun yanındaki
bir içindekiler listesi her bölüme götürür; 721 px'ten itibaren düğmeler pencerenin altında
kalır (3.11.0).

- **Adaptör.** *Bu bilgisayardaki adaptörler* şu an takılı olanları listeler (Linux: marka,
  sürücü ve USB seri numarasıyla CAN arayüzleri; Windows: CANlib kanalları; her zaman
  benzetilmiş hat); birini seçmek alanları doldurur. Bir Linux arayüz adı (`can0`)
  adaptörler başka bir sırayla takılınca değişebilir: **USB seri numarası** (ya da **USB
  portu**, `1-2.3`) adı ne olursa olsun aynı adaptörü bulur; aynı türden iki adaptörü
  bunlardan biri ayırt eder. Birden fazla kanalı olan bir adaptörde sonuna `:N` ekleyin
  (`014244-27449:1`, port için `1-2.3:1`): 0'dan sayılan N numaralı kanal. Eklenmezse kanal
  arayüz adından bulunur; o ad artık başka bir adaptörünse ilk kanal kullanılır (günlük bunu
  söyler). Seri numarasında `:N` olan bir adaptörü ödünç vermek için USB portunu da yazın.
- **Bit zamanlaması.** Bit hızı (5 kbit/s ile 1 Mbit/s arası), veri bit hızıyla **Klasik
  CAN** ya da **CAN FD** (15 Mbit/s'e kadar; Leaf v3 8'e kadar çıkar) ve bus-off sonrası
  yeniden başlama süresi (100 ms; 0: yalnızca elle). *Gelişmiş bit zamanlaması*: iki evrenin
  örnekleme noktaları, SJW (128'e kadar), zaman kuantumu (1 ms'ye kadar) ve segmentleri (her
  biri 256 kuantuma kadar) — bunların verdiği bit hızı da bit hızı gibi denetlenir —, tek
  deneme (kimsenin onaylamadığı bir çerçeve yeniden denenmez), *Her hat hatasını bildir*
  (berr-reporting; sürücüsünde bu mod olmayan bir adaptör, örneğin bir MCP2515, onsuz
  ayarlanır) ve **Adaptörün bit zamanlamasını ve modlarını ayarla**: işaretini
  kaldırırsanız ser2netweb adaptörü hiç değiştirmez, yalnızca çalıştırdığını okur
  (`bus.manage`).
- **Sürücü testleri için modlar** (*Gelişmiş bit zamanlaması* içinde): bir CAN sürücüsü
  test edilirken (bir STM32 FDCAN, NXP FlexCAN, Bosch M_CAN, MCP2518FD …), test tezgâhındaki
  adaptör cihazın çalıştırdığına uysun ya da onun uç durumlarını kışkırtsın diye. Her biri
  varsayılan olarak kapalıdır, bu da *istenmedi* demektir: var olan hatlar ve API çağrıları
  anlamlarını korur.

  | Ayar (`bus.…`) | `ip link … type can` | Ne yapar |
  |---|---|---|
  | **Klasik DLC 9 ile 15 arası** (`cc_len8_dlc`) | `cc-len8-dlc on` | 8 baytlık klasik bir çerçeve 9 ile 15 arası bir DLC taşıyabilir, öyle alınır ve gönderilir (yoksa böyle bir DLC ile gönderilen çerçeve DLC 8 olarak çıkmak yerine reddedilir, `raw-dlc-off`) |
  | **Geri döngü (loopback)** (`loopback`) | `loopback on` | adaptörün gönderdiği kendisine geri gelir ve hatta hiçbir şey çıkmaz (yalnızca adaptörün testi) |
  | **Onayı varsay (presume-ack)** (`presume_ack`) | `presume-ack on` | kimsenin onaylamadığı bir çerçeve gönderilmiş sayılır: yalnız bir düğüm hata pasife geçmek yerine çalışmayı sürdürür |
  | **Üçlü örnekleme** (`triple_sampling`) | `triple-sampling on` | bit başına üç örnek (düşük bit hızlarında klasik CAN) |
  | **CAN FD non-ISO** (`fd_non_iso`) | `fd-non-iso on` | ISO 11898-1:2015 öncesi biçimde CAN FD çerçeveleri (Bosch'unki, CRC'de stuff sayısı olmadan), eski denetleyiciler için; CAN FD ister. Bir ISO ve bir non-ISO düğüm birbirinin CAN FD çerçevelerini CRC hatalarıyla bozar |
  | **Verici gecikme dengelemesi** (`tdc_mode`: boş, `auto`, `manual`, `off`; `tdcv`, `tdco`, `tdcf`) | `tdc-mode …`, `tdcv N tdco N tdcf N` | yaklaşık 1 Mbit/s üstündeki CAN FD veri evresi kendi bitlerini alıcı-vericinin (transceiver) döngü gecikmesi kadar geç örnekler; TDC örnekleme noktasını bu kadar kaydırır. Boş: sürücü karar verir (Linux, veri ön bölücüsünün 1 ya da 2 olduğu yerde onu auto modda açar); `auto`: denetleyici gecikmeyi ölçer, `tdco` (ve `tdcf`) ile ya da `tdco` olmadan (0), o zaman `tdco`'yu sürücü hesaplar (Linux onu veri örnekleme noktasına koyar ve veri ön bölücüsü 2'den büyükken `tdco`'suz auto'yu reddeder); `manual`: `tdcv` ve `tdco` verildiği gibi; `off`. `tdcf` bir `tdco` ile birlikte verilir. Değerler CAN saat periyodu sayar (çekirdeğin "minimum time quanta"sı; veri ön bölücüsü 1 iken bunlar veri evresinin zaman kuantumlarıdır), adaptör kendi sınırlarını bildirmedikçe 0 ile 127 arası. CAN FD ister (Linux 5.16, iproute2 5.16) |

  Bunlardan birini yapamayan bir adaptör, hiçbir şey değişmeden önce onu nedeniyle reddeder:
  form ve Ayarlar sekmesi onu grileştirir (sürücünün bildirdiği modlardan, Linux 6.0 ve
  sonrası; TDC'yi arayüzün hiçbir TDC sınırı bildirmediği yerde de — Linux 5.16 ve sonrası
  TDC'si olan bir sürücü için bunları bildirir; python-can üzerinden bir Kvaser kanalının
  modlarını CANlib'den, bkz. [Windows](#windows-python-can-üzerinden-kvaser-canlib), diğer
  arayüzler için hiçbirini) ve onu yine de isteyen bir hat onsuz çalışır, nedeni hattın durum
  uyarısında yazar (`settings.warning`). Hattın durumu adaptörün gerçekte çalıştırdığını
  gösterir (`settings.actual`, çekirdekten geri okunur: modlar ve TDC değerleri; auto modda
  ölçülen `tdcv` `link.detail.tdc` içindedir; CANlib üzerinden onun söyledikleri) ve
  `settings.differs` bunun istenenden farklı olduğunu söyler. Benzetilmiş hatta hepsi vardır:
  loopback, presume-ack, non-ISO ve cc-len8-dlc gerçek bir hattaki gibi davranır, üçlü
  örnekleme ve TDC kabul edilir ve hiçbir şeyi değiştirmez. CAN FD'yi kapatmak non-ISO'yu ve
  TDC'yi de *istenmedi*ye geri alır; TDC modunu değiştirmek de, değişiklik onları da
  belirtmedikçe, modun alamayacağı değerleri (sürücünün seçimi ve off için `tdcv`, `tdco` ve
  `tdcf`; auto için `tdcv`) geri alır (form ve Ayarlar sekmesi, bir PATCH,
  `PUT .../settings`, akış).
- **Dinle ya da hatta katıl** — en önemli seçim; form birini seçtirir:
  - **Sadece dinle** — adaptör hiç onay vermez ve hiç göndermez. Her hatta güvenlidir: diğer
    düğümler onu fark etmez. Hiçbir şey gönderilemez.
  - **Hatta katıl** — aldığı her çerçeveyi onaylar, hata çerçeveleri gönderir ve gönderme
    açıkken gönderebilir.

  **Tek hedefli bir test tezgâhında** hedefin çalışıp çalışmayacağını bu belirler. Bir CAN
  çerçevesi ancak en az bir başka düğüm onu onaylayınca gönderilmiş sayılır. Adaptör sadece
  dinlerken hatta yalnız olan bir hedef hiç onay almaz, her çerçeveyi tekrar tekrar gönderir
  ve hata pasife geçer (gönderme sayacı 128'de durur, bu yüzden hiç bus-off olmaz): trace o
  zaman hata çerçeveleri gösterir, tek bir geçerli çerçeve göstermez. Adaptör hatta
  katılırken aynı hedef çalışır — ama yalnızca adaptör onu onayladığı için: "yalnızca analizör
  takılıyken çalışan" bir düğümün gerçek hattında başka bir eşi yoktur. Teşhis sekmesi hangi
  durumu gördüğünü söyler. Seçimsiz kaydedilmiş bir hat (bir API çağrısı, eski bir dosya)
  sadece dinler.
- **Gönderme.**
  - **Çerçeve gönderilebilir** (varsayılan olarak kapalı): hat sayfasında operatörler,
    operator token'lı REST ve akış istemcileri ve gönderebilen ağ servisleri tarafından.
    Adaptör sadece dinlerken, bu ayar ne derse desin hiçbir şey gönderilemez.
  - **Gönderilebilecek kimlikler**: boş = hepsi; hex kimlikler ve aralıklar, 29 bitlik bir
    kimlik sonunda `x` ile: `100-1FF, 7DF, 18DA0000x-18DAFFFFx`. Başka her şey reddedilir
    (`id-not-allowed`).
  - **Hız sınırı**: istemci başına saniyedeki çerçeve (0: yok).
  - **Operatörler bit zamanlamasını değiştirebilir** (yoksa yalnızca yöneticiler).
  - *Diğer gönderme ayarları*: bir çerçevenin vazgeçilmeden önce ne kadar bekleyebileceği
    (`max_age_ms`, 2000), adaptörün içinde aynı anda bulunan çerçeveler (`window`, 1 ile 8
    arası, 4), tek başına gönderen bir istemcinin adaptörün içinde bulundurabileceği hat
    süresi (**Tek gönderen için grup gönderimi**, `burst_ms`, 0 ile 50 ms arası, 8; yalnızca
    her çerçeveyi doğrulayan bir adaptörde; en fazla 32 çerçeve, SocketCAN'de ayrıca en fazla
    arayüzün `txqueuelen` değeri, varsayılan 10: `ip link set can0 txqueuelen 32` bütün bir
    grubu içeri alır; 0: 3.12.0 öncesindeki gibi yalnızca pencere), yol takılı sayılmadan
    önce doğrulamasız ne kadar geçebileceği (`stuck_ms`,
    300), bir istemcinin bekletebileceği çerçeveler (`session_queue`, 1000), üstünde üretilen
    trafiğin (periyodik çerçeveler, yük üreteci, rest-bus simülasyonu) beklediği hat yükü
    (`max_load_percent`, 0: hiçbir zaman), en uzun kilit (`locks.max_minutes`, 240).
- **Ağ servisleri** (socketcand, SLCAN, cannelloni, pcapng), her biri kapalı, bkz.
  [Ağ servisleri](#ağ-servisleri). **Adaptörü ödünç verme (USB/IP)**: bkz.
  [Ödünç verme](#adaptörü-usbip-ile-ödünç-verme). **Sinyaller**, **Alarmlar**, **MQTT**: bkz.
  [Sinyaller …](#sinyaller-rest-bus-simülasyonu-alarmlar-mqtt). **Kayıt**: sunucunun trace ve
  onun indirmesi için tuttuğu son çerçeve sayısı (100 000).

Form, adaptör sadece dinlerken gönderme açıksa ve adaptör gönderme kapalıyken hatta
katılıyorsa uyarır (reddetmez): adaptör yine de her çerçeveyi onaylar.

**Gönderme nedeniyle reddedilir**, her çerçeve ayrı ayrı: `stopped`, `listen-only`,
`tx-disabled`, `not-allowed` (bir viewer), `locked`, `id-not-allowed`, `fd-on-classic-bus`,
`raw-dlc-off` (cc-len8-dlc'siz bir hatta 9 ile 15 arası bir DLC), `bad-frame`, `bad-length`,
`rate-limit`, `queue-full`; sonradan `expired`, `flushed` ya da `failed`. Gönderilen bir
çerçevenin sonucu, sıra numarası ve zaman damgalarıyla `sent`'tir.

**Kilitler.** Bir operatör, birkaç dakikalığına ve herkesin gördüğü bir notla **gönderme
kilidini** (yalnızca onun oturumları gönderebilir; diğerlerinin bekleyen çerçeveleri `locked`
ile reddedilir) ve/veya **ayar kilidini** (bit zamanlamasını yalnızca o değiştirebilir) alır
(Gönder sekmesi, `ser2netweb-can lock`, REST API). Bir kilit, hat bu sırada yeniden başlatılsa
da süresi dolunca kendiliğinden biter (ser2netweb'in kendisi yeniden başlarsa kilit kalkar);
yöneticiler bir kilidi kırabilir. Kilidin sahibi bir kişidir: bir tarayıcının ya da
kişisel erişim token'ının hesabı (aynı kilidi paylaşırlar) ya da bir yöneticinin verdiği bir
token için `api-token:NAME`.

**Canlı ve varsayılan.** Bir hattın değişiklikleri hemen uygulanır ve bir eşlemeninkiler gibi
**canlıdır** ([Canlı ve varsayılan ayarlar](kilavuz/live-settings.md)): form (**Uygula**),
başlatma ve durdurma, periyodik liste, veritabanları ve çalışan hatta ayarlanan bit
zamanlaması ve modlar (**Ayarlar** sekmesi, *Bit zamanlaması* sekmesinin *Hat çalışırken
uygula*'sı, `ser2netweb-can set`, `PUT .../settings`, akışın `settings`'i); bunlar artık
yalnızca hat yeniden başlayana kadar sürmez. `config.json` hattın **varsayılanını**, yani
ser2netweb'in bir sonraki başlangıçta çalıştıracağını tutar. Liste ve hattın sayfası bir
**Canlı değişiklik** etiketi (canlı silinen bir hat: gri bir **Canlı silindi** satırı;
klasörü veritabanları ve oynatmalarıyla korunur), form ve sayfa da **Varsayılandan farklar**ı
gösterir; bir yönetici değişikliği **Varsayılan olarak kaydet** (ya da formun **Uygula ve
varsayılan olarak kaydet**'i) ile korur ya da **Varsayılana dön** ile bırakır; bunun ardından
ayarları canlı değiştirilmiş bir hat varsayılan ayarlarla yeniden başlar. Canlı olarak
ayrılan bir veritabanı dosyası, varsayılan onu bağladıkça kalır (DELETE'in yanıtı
`"kept": true` der) ve hiçbiri bağlamayınca gider. Ayar paneli, hattın izin verdiği yerde
operatöre açık kalır; hattı varsayılan olarak kaydetmek, düzenlemeleri gibi, yönetici ister.

## Linux'ta bit hızı

Bir SocketCAN arayüzünün bit zamanlamasını ya da modlarını değiştirmek, onu bus-off sonrası
yeniden başlatmak ve gönderme kuyruğunu boşaltmak `CAP_NET_ADMIN` ister. ser2netweb
yetkisiz çalışır, bu yüzden **yardımcıya** sorar; yardımcı yoksa arayüzü yalnızca olduğu
gibi kullanabilir.

### Root yardımcısı

`ser2netweb-helper.service`, ser2netweb için, bir yöneticinin listelediği arayüzlerde o
birkaç işi yapan ve başka hiçbir şey yapmayan küçük bir root servisidir (varsayılan olarak
kapalı).

- `.deb` / `.rpm` (ve APT / DNF depoları) tarafından
  `/usr/lib/systemd/system/ser2netweb-helper.service` olarak **kurulur**, etkinleştirilmez.
  `/opt/ser2netweb` içindeki bir kaynak checkout'u:
  `packaging/systemd/ser2netweb-helper.service`; `/usr/local/bin` içindeki standalone binary:
  `packaging/systemd/ser2netweb-helper-standalone.service` (onu
  `/etc/systemd/system/ser2netweb-helper.service` olarak kopyalayın). Yardımcı aynı
  programdır (`ser2netweb helper` ya da bir checkout'tan `python3 -E -s -m ser2netweb.helper`).
- **İzin listesi** `/etc/ser2netweb/helper.json` (root'un, başka kimsenin yazamadığı; yoksa
  ya da bozuksa hiçbir şeye izin verilmez; her istekte yeniden okunur). Bir giriş bir
  arayüzü, bir USB seri numarasını ya da ikisini birden belirtir:

  ```json
  {"can": [{"interface": "can0"}, {"usb_serial": "012345"}],
   "max_rcvbuf": 8388608}
  ```
  Örnek: [`packaging/can/helper.json`](../../packaging/can/helper.json) (paketler:
  `/usr/share/doc/ser2netweb/examples/helper.json`).
- **Etkinleştirin:**
  ```bash
  sudo install -d -m 0755 /etc/ser2netweb
  sudoedit /etc/ser2netweb/helper.json          # kurabileceği arayüzler
  sudo systemctl enable --now ser2netweb-helper
  journalctl -u ser2netweb-helper               # her istek, soran pid ve uid ile
  ```
- **Neler yapabilir**, izin listesindeki bir arayüz için: bit zamanlamasını ve modları
  ayarlamak (down, `ip link set … type can …`, up; sürücü testleri için modlar yalnızca birini
  açmak ya da açık olduğu yerde kapatmak için belirtilir ve TDC değerleri denetlenmiş tam
  sayılar olarak geçirilir; TDC off yalnızca çekirdeğin TDC bildirdiği yerde belirtilir;
  adaptörde olmayan, arayüz kapanmadan önce reddedilir ve bir seçenek için fazla eski bir `ip`
  — iproute2 5.16 öncesinde `tdc-mode` gibi — öyle adlandırılır), onu bus-off sonrası yeniden
  başlatmak, gönderme kuyruğunu boşaltmak (down + up) ve ser2netweb'in kendi CAN soketinin alma
  tamponunu büyütmek (`max_rcvbuf`'a, 8 MiB'a kadar). Ayrıca hat sayfasındaki **LED'ini yakıp
  söndür** ve `POST /api/v1/can/buses/{id}/identify` (operatörler) için bir adaptörün LED'ini
  yakıp söndürür (`ethtool --identify`). [Ödünç verme](#adaptörü-usbip-ile-ödünç-verme)
  drop-in'i ile izin listesindeki USB cihazlarını da ödünç verir. `/run/ser2netweb/helper.sock`
  üzerinde dinler (0660, grup `ser2netweb`) ve yalnızca root'a ve `ser2netweb` hesabına yanıt
  verir. `CAP_NET_ADMIN` ile ve başka hiçbir yetki olmadan, sıkı bir korumalı alanda (sandbox)
  çalışır (`systemd-analyze security ser2netweb-helper`).

**systemd olmadan** (bir pip ya da sanal ortam kurulumu, hızlı bir deneme): yardımcıyı aynı
kurulumdan, root olarak, ser2netweb'in çalıştığı hesap için elle çalıştırın. Varsayılanları
paketlerin `ser2netweb` hesabı ve grubudur; kendinizinkileri `--user` ve `--group` ile
belirtin:

```bash
sudo ~/venv/bin/ser2netweb helper --user "$USER" --group "$(id -gn)"
```

Ön planda kalır (Ctrl+C durdurur) ve aynı soket üzerinde dinler
(`/run/ser2netweb/helper.sock`, yoksa oluşturulur); `--allow FILE` başka bir izin listesi
belirtir, o da root'un olmalı ve başka kimse ona yazamamalıdır. Bunu kendi bilgisayarınızla
sınırlı tutun: root o zaman hesabınızın değiştirebildiği bir klasörden kod çalıştırır;
systemd birimleri bundan kaçınır (programları root'undur).

Yardımcı çalışırken hat sayfasının ayarları, `ser2netweb-can set` ve python-can arayüzü bit
hızını canlı değiştirir ve yeniden takılan bir adaptör hattın ayarlarını yeniden alır. Yoğun
bir hatta büyük alma tamponu önemlidir: Linux 6.17'ye kadar çekirdeğin varsayılan sınırı
(`net.core.rmem_max`) yalnızca birkaç yüz çerçeve alır, saniyede 20 000 çerçevede kabaca
25 ms; yardımcı olmadan o sysctl'i büyütmek aynı işi görür.

### systemd-networkd

Yardımcı olmadan, arayüz her göründüğünde onu systemd-networkd kursun:
[`packaging/can/80-can.network`](../../packaging/can/80-can.network) (paketler:
`/usr/share/doc/ser2netweb/examples/80-can.network`) bit hızını, örnekleme noktasını,
yeniden başlama süresini ve hat hatası bildirimini içerir; CAN FD ve sadece dinleme yorum
olarak durur.

```bash
sudo cp 80-can.network /etc/systemd/network/80-can.network   # [Match] bölümünü ve hızları düzenleyin
sudo systemctl enable --now systemd-networkd
sudo networkctl reload && sudo networkctl reconfigure can0
ip -details link show can0                                    # adaptörün çalıştırdıkları
```

Sonra hattın formunda da aynı ayarları verin (bit hızı, FD, sadece dinle ya da hatta katıl,
yeniden başlama süresi, hat hatası bildirimi: formda açıktır, `ip link`'te
`berr-reporting on` verilmezse kapalıdır) ya da **Adaptörün bit zamanlamasını ve
modlarını ayarla** işaretini kaldırın: yoksa hat sayfası adaptörün istenenden farklı
ayarlarla çalıştığını söyler. Aynı arayüz için networkd'yi ve yardımcıyı birlikte
kullanmayın. Elle, bir kez:
`sudo ip link set can0 type can bitrate 500000 restart-ms 100 && sudo ip link set can0 up`.

### Docker

Bir SocketCAN arayüzü host'un ağına aittir: konteyner onu yalnızca `network_mode: host`
(`--network host`) ile görür. İmajda python-can ve cantools vardır. Yardımcı Docker ile
kullanılmaz: bit hızını host'ta ayarlayın (systemd-networkd ya da `ip link`), konteynerdeki
ser2netweb onu okur. Ödünç verme yardımcıyı ister ve bir konteynerden kullanılamaz. Daha
fazlası: [DOCKER.md](DOCKER.md#can-hatları).

## Sayfalar

Üst çubukta **CAN**: durumları, adaptörleri, bit hızı ve modları, saniyedeki çerçeve sayısı
ve yükü, sayaçlarıyla hata durumu ve istemcileriyle hatlar; satırda Başlat / Durdur
(operatörler) ve Aç, bir de **Diğer** menüsünde Yeniden başlat (operatörler), Düzenle ve Sil
(yöneticiler; 3.11.0, panodaki bir eşlemenin satırı gibi); canlı değişikliği olan bir hattın
etiketi vardır (yöneticiler için menüde *Varsayılan olarak kaydet* ve *Varsayılana dön* ile)
ve bir uyarı hatların canlı değişikliklerini sayar. Bir hattın sayfası onun **Değişiklik geçmişi**ne bağlantı
verir: yapılandırmanın onu değiştiren sürümleri, farklar ve *O hâline geri yükle*
(yöneticiler; canlı bir değişiklik, MQTT parolaları olmadan:
[rehber](kilavuz/change-history.md)). `/can/bittiming` bit zamanlaması hesaplayıcısıdır,
`/can/timeline` seri + CAN zaman çizelgesi (operatörler). Bir operatör, adaptör
destekliyorsa hattının sayfasındaki **LED'ini yakıp söndür** ile adaptörün LED'ini yakıp
söndürür (`POST
/api/v1/can/buses/{id}/identify {"seconds": 5}`; CANlib üzerinden bir Kvaser ya da Linux'ta
yardımcı üzerinden, Linux 6.17'den itibaren `kvaser_usb` sürücüsünün bir adaptörü; diğer
SocketCAN sürücülerinde düğme yoktur, daha eski bir çekirdek de LED'i yakıp söndüremez).

![CAN hatları: benzetilmiş tek bir hatta iki adaptör ve durdurulmuş bir hat](../screenshots/tr/can-01-buses.png)

Bir hattın sayfasında hattı her 2 saniyede bir izleyen bir başlık vardır (durum, *Hattaki
durum*: hata durumu, hata sayaçları, saniyede giren ve çıkan çerçeve, hat yükü, giren ve
çıkan çerçeveler, **Kayıp**, bit hızı ve mod, istemciler); dikkat isteyen durumlar için
uyarılarıyla (adaptör yok, ödünç verildi, bus-off, hata pasif, takılı bir gönderme yolu,
istenenden farklı ayarlar, kilitler, teşhisin en kötü bulgusu, etkin alarmlar, çalışan bir
simülasyon ya da iş). **Bilgisayarından bağlan**, bu hat ve bu sunucu için kopyalanacak
satırları içerir: istemcinin kurulum satırı, sunucu ve token değişkenleri, `dump`, `send`,
Kvaser ve vcan köprüleri, Wireshark, python-can ve açık servislerin tarifleri. Sekmeleri
dört grupta toplanır (3.10.0): **Canlı** (hattın şu an taşıdığı), **Kayıtlar** (ondan
saklanan), **Gönderim** (bu düğümün gönderdiği) ve **Kurulum** (hattın kendisi); ← ve →
gruplar arasında da geçerek hepsini dolaşır. Bir sekmeyi kimin gördüğü tablodadır (bir
viewer'da **Gönderim** grubu yoktur):

| Grup | Sekme | Kim | Ne |
|---|---|---|---|
| Canlı | **Trace** | herkes | canlı çerçeveler, en yenisi altta (sayfa en yeni 20 000'ini tutar): duraklat, temizle, bir kimlik süzgeci (`123, 7E0-7EF, 18DA00F1x, 100/700`), hata çerçeveleri ve kendi çerçeveleri açık ya da kapalı, zaman olarak saat, ilk çerçeveden beri, önceki çerçeveden beri ya da aynı kimliğin öncekinden beri; hata çerçeveleri sözcüklerle; bir tıklama bir çerçevenin her şeyini (ve sinyallerini) gösterir. *Gösterileni şu biçimde kaydet* (candump, CSV) ve *Hattın son çerçevelerini şu biçimde indir* (candump, Vector ASC, CSV, PEAK TRC, pcapng) |
| Canlı | **Kimlikler** | herkes | kimlik başına bir satır: sayı, hız, en kısa/ortalama/en uzun periyot, değişen baytları vurgulanmış son veri, son görülme; 10 sn ya da daha uzun süre düzenli gelmiş bir kimlik geciktiğinde *sessiz* (bir isteğin yanıtları ya da kısa bir test koşusu değil) |
| Canlı | **Sinyaller** | herkes (gönderme: operatörler; veritabanları: yöneticiler) | hattın veritabanları, birimleriyle çözülmüş değerler ve küçük grafikler (bir artı imleci grafikten bir değer okur: üzerine gelin ya da grafiğe odaklanıp ← → Home End kullanın), sinyal değerleriyle bir mesaj gönderme |
| Kayıtlar | **Kayıt** | herkes (yakalamalar, silme: operatörler; sürekli iz kaydı: yöneticiler) | hattın sunucudaki dosyaları (indir, sil), kara kutunun son çerçeveleri dışa aktarması, tetikleyicileriyle yakalamalar, sürekli iz kaydı; bkz. [Kayıt](#kayıt) |
| Kayıtlar | **Oynatma** | operatörler | bir kaydın ya da kendi kayıt dosyanızın hatta oynatılması: hız, turlar, bir pencere, kimlik süzgeci ve yeniden eşleme, adım modu, duraklatma |
| Kayıtlar | **Geçmiş** | herkes (çerçevelerin kendileri: operatörler) | hattın trafik geçmişi: oturumları ve kaydedilen çerçeveleri, arama, indirmeler; bkz. [Geçmiş sekmesi](kilavuz/traffic-history.md#geçmiş-sekmesi) |
| Kayıtlar | **Günlük** | herkes | hattın günlüğü (`logs/can/<bus id>.log`, 3.8.0): başlatmalar, durdurmalar ve yeniden başlatmalar, canlı uygulanan ya da uygulanamayan ayarlar, servisleri, sinyalleri ve ödünç verme, hatalar; en yenisi önce, son 1000 satırı, sekme gösterilirken 5 sn'de bir yenilenir |
| Gönderim | **Gönder** | operatörler | sonucu sade bir dille gösterilen tek bir çerçeve (cc-len8-dlc'li bir hatta: 9 ile 15 arası bir DLC ile); periyodik liste; **Boşalt** (bekleyenleri ve adaptörün kendi kuyruğunu atar: Linux'ta yardımcı üzerinden); **Bus-off sonrası yeniden başlat**; gönderme ve ayar kilitleri |
| Gönderim | **Simülasyon** | operatörler | bir veritabanının düğümlerinin rest-bus simülasyonu |
| Gönderim | **Araçlar** | operatörler | iş olarak sürücü test araçları: ilerleme, iptal, sonuçlar (JSON, CSV) |
| Kurulum | **Ayarlar** | yöneticiler (izin verildiğinde operatörler) | bit hızı, FD ve veri hızı, örnekleme noktaları, yeniden başlama süresi, sadece dinle / hatta katıl, tek deneme, sürücü testleri için modlar ve TDC (adaptörde olmadığı yerde gri), canlı: hattın, onu yeniden başlatmadan yapılan canlı bir değişikliği; *Varsayılan olarak kaydet* ile korunur (yöneticiler) |
| Kurulum | **Bit zamanlaması** | herkes | adaptör bildiriyorsa onun kendi sınırlarıyla hesaplayıcı; sonuç çalışan hatta hemen ayarlanır (*Hat çalışırken uygula*: yöneticiler, hattın izin verdiği yerde operatörler) ya da hattın ayarlarına konur, bu da hattı yeniden başlatır (*Uygula ve hattı yeniden başlat*: yöneticiler); bit hızı taraması |
| Kurulum | **Teşhis** | herkes | büyük olasılıkla neyin yanlış olduğu, en kötüsü önce, ne denenebileceğiyle; bu bilgisayarın CAN sağlık raporu |
| Kurulum | **İstemciler** | herkes | kim bağlı: sayfalar, akış istemcileri, servis istemcileri, işler; aldıkları, kaybettikleri, gönderdikleri ve reddedilenleriyle; her servisin durumu ve adresi |
| Kurulum | **Ödünç** | hat ödünç verilebiliyorsa | ödünç almak, uzatmak ve geri vermek, bağlama (attach) komutları |

![Kimlikler sekmesi: her kimliğin sayısı, hızı, periyodu ve son verisi](../screenshots/tr/can-03-identifiers.png)

## Geliştirici PC'lerinden: paylaşımlı ve özel mod

Laboratuvardaki adaptörü bir geliştirici PC'sinden kullanmanın iki yolu vardır ve hiçbiri tek
başına yerel olarak takılı bir adaptörün verdiği her şeyi vermez.

- **Paylaşımlı mod** (varsayılan): adaptör ser2netweb'de kalır ve ser2netweb hattı herkese
  dağıtır. Aynı anda birçok kişi, roller, kilitler ve denetim kaydıyla; PC hatta tarayıcı,
  `ser2netweb-can`, python-can, yerel bir vcan ya da Kvaser sanal kanalı veya bir ağ
  servisi üzerinden ulaşır.
- **Özel mod** (ödünç verme): adaptörün USB bağlantısı bir süreliğine USB/IP ile tek bir
  PC'ye taşınır; orada üreticinin kendi sürücüsü ve araçlarıyla takılıymış gibi görünür. Bu
  sırada hat sunucuda durdurulur ve başka kimse onu görmez.

| | Paylaşımlı mod | Özel mod (ödünç verme) |
|---|---|---|
| Kim | aynı anda birçok PC ve kişi | tek bir PC, birkaç dakikalık bir ödünç süresi için |
| PC'de ne var | ser2netweb üzerinden hat | USB adaptörün kendisi |
| Kvaser sürücüsü, CanKing, CANlib programları | bir Kvaser sanal kanalı üzerinden (Windows), program sanal kanal açabiliyorsa | yerel bir adaptördeki gibi |
| Sanal kanal açmayan CANlib programları (birçok üretici flash aracı), J2534 / RP1210, Kvaser'in cihaz araçları | hayır | yerel bir adaptördeki gibi (henüz denenmedi) |
| Bit hızı, bus on/off, bus-off sonrası yeniden başlatma | ser2netweb üzerinden (Ayarlar sekmesi, `ser2netweb-can set`, python-can arayüzü), herkes için aynı, ayar kilidi altında; vcan üzerinde `ip link` ya da bir aracın hat parametreleri penceresiyle değil | aracın kendi yolu |
| Zaman damgaları | akışta, python-can arayüzünde, pcapng'de ve trace'te sunucununki ve adaptörünki; yerel bir vcan ya da sanal kanaldaki programlar oradaki varış zamanını görür | yereldeki gibi |
| Bir çerçevenin sonucu, hata sayaçları, hat durumu | python-can arayüzü, `ser2netweb-can` ve sayfalar üzerinden; yerel vcan her zaman sağlıklı görünür (hattın hata çerçeveleri ona yazılır), Kvaser sanal kanalları hata çerçevelerini ayrıntısız alır | yereldeki gibi |
| Çerçeve başına sonucuyla tek deneme, cihazın hat istatistikleri, CANlib nesne tamponları | hayır (tek deneme bütün hattın bir ayarıdır) | yereldeki gibi |
| Sıkı gönderme zamanlaması | bir aracın kendi zamanlayıcıları ağın dalgalanmasını (jitter) alır; düzenli periyotlar sunucudaki periyodik işlerden gelir (python-can'in `send_periodic`'i, periyodik liste: mutlak zamanlar, kayma yok) ve köprüler küçük aralıkları korur | yereldeki gibi, artı ağ üzerinden USB/IP |
| Bu sırada sunucunun izlemesi ve diğer kullanıcılar | evet | hayır: ödünç verilmişken hat durur |
| Adaptörün firmware güncellemesi | hayır | desteklenmiyor: yerel olarak takın |
| Sunucu | Linux ya da Windows | yardımcıyla Linux; Windows bir sunucu: elle usbipd-win |
| Geliştirici PC'si | tarayıcısı olan her şey; istemci Windows, Linux, macOS'ta | Linux (root, `vhci-hcd`, adaptörü tanıyan bir çekirdek: Leaf v3 için 6.9) ya da Windows (usbip-win2); macOS istemcisi yok |
| Ağda | akış için HTTPS ve bir token; düz servislerin parolası yok | USB/IP'de şifreleme ve kimlik doğrulama yok: LAN ya da bir SSH tüneli |

İki mod da fiziksel kısmı yapamaz (kablolama, sonlandırma, bir osiloskop, adaptörü çıkarıp
yeniden takma), ağın gidiş-dönüş süresini bir tepkiden çıkaramaz (ölçümler kesin kalır: zaman
damgaları adaptörün yanında alınır) ya da diğer kullanıcılar ve sunucunun izlemesi hattı
görmeyi sürdürürken tek bir kişiye üreticinin yazılım yığınını veremez. Adaptörden bir bus-off da
kışkırtılamaz: Leaf v3 hata çerçevesi üretmez (CAN-H'yi CAN-L'ye kısa devre yapan bir
düzenek üretir).

## Erişim token'ları

İstemci, python-can arayüzü ve betikler bir token ile oturum açar. Kendinizinkini
**Ayarlar → Erişim token'ları** altında oluşturun (bir kez gösterilir): sizin adınıza,
rolünüzün şu anki hâliyle ve en fazla ona verdiğiniz rolle çalışır; denetim kaydı ve
kilitler sizin adınızı yazar. Bir *viewer* token'ı izler; bir hattı başlatıp durdurmak,
göndermek, kilitler, boşaltma, periyodik çerçeve eklemek, araçlar ve bir ödünç *operator*
ister; hat ayarlarını değiştirmek admin'i ya da hattın izin verdiği yerde operator'ü ister;
hat oluşturmak, düzenlemek ve silmek ve veritabanı saklamak admin ister. Yöneticiler adlı
token'lar da verebilir (**Ayarlar → REST API token'ı → Diğer token'lar**); bunlar
`api-token:NAME` olarak çalışır. Bir token'ı `Authorization: Bearer <token>` olarak gönderin;
düz `http://` üzerinden okunabilir biçimde gider, bu yüzden güvenmediğiniz bir ağda HTTPS
kullanın. Bir yönetici hesapların kendi token'larını kapatabilir (*Erişim token'ları*'nın
sonundaki anahtar): token'lar silinmez, ama yeniden açılana kadar istemci ve açık akışlar
401 `personal access tokens are switched off` alır ve onlardan biriyle ödünç verilmiş bir
adaptör [geri döner](#ödünç-bittiğinde).

## İstemci tarifleri

İstemci paketi **`ser2netweb-can`** bu depodadır,
[`clients/ser2netweb-can`](../../clients/ser2netweb-can/README.md), **MIT lisansı** altında
(sunucu AGPL-3.0 ya da ticari lisanslıdır), böylece her test yazılımına girebilir. Python
3.9 ya da sonrası; yalnızca `websockets` gerekir (python-can arayüzü ve Kvaser köprüsü için
python-can):

```bash
pip install "ser2netweb-can[python-can]"
# ya da bir checkout'tan: pip install "./clients/ser2netweb-can[python-can]"
export SER2NETWEB_URL=https://lab-pc:8080 SER2NETWEB_TOKEN=s2n_...
```

URL, tarayıcının gösterdiği yönetim arayüzü adresidir. README'sinde her komut, seçenek ve
ayar vardır; aşağıdaki tarifler sık kullanılanlardır. `lab-can` hattın adı yerine geçer.

### ser2netweb-can

```bash
ser2netweb-can buses                                  # sunucudaki hatlar
ser2netweb-can status lab-can
ser2netweb-can dump lab-can --filter 7E8:7F8          # candump -L satırları; --format json
ser2netweb-can send lab-can 123#DEADBEEF 18DAF110#0201050000000000
ser2netweb-can send lab-can 123#1122334455667788_C    # DLC 12: cc-len8-dlc'li bir hat
ser2netweb-can set lab-can --bitrate 250000           # değiştirme hakkı gerekir
ser2netweb-can set lab-can --cc-len8-dlc --fd-non-iso --tdc-mode auto --tdco 15
ser2netweb-can lock lab-can --minutes 30 --note "flashing the ECU"
```

`set` sürücü testleri için modları da alır, her birini geri dönüş yoluyla: `--fd-non-iso` /
`--iso`, `--cc-len8-dlc` / `--no-cc-len8-dlc`, `--loopback` / `--no-loopback`,
`--presume-ack` / `--no-presume-ack`, `--triple-sampling` / `--no-triple-sampling`,
`--tdcv`, `--tdco`, `--tdcf` ile `--tdc-mode auto|manual|off|default`; adaptörde olmayan bir
mod nedeniyle reddedilir (çıkış kodu 1). `dump`, alınan 9 ile 15 arası bir DLC'yi can-utils
gibi gösterir (`123#1122334455667788_C`, bir uzak isteğinki `123#R8_C`); Trace sekmesinin
candump olarak *Gösterileni şu biçimde kaydet*'i de öyle.

Kendiliğinden yeniden bağlanır ve kaçırdığı çerçeveleri ister (hat yeniden başladıktan sonra
yeni çalışmanın hâlâ tuttuklarının hepsini: çerçeveleri yeniden 1'den numaralanır);
alamadığı bildirilir, asla atlanmaz. Sunucunun kalıcı olarak bitirdiği (token iptal edildi,
hat silindi) bir `dump` ya da `pcap` çıkış kodu 3 ile biter.

### python-can

python-can arayüzü `ser2netweb` (istemciyle birlikte kurulur):

```python
import can
bus = can.Bus(interface="ser2netweb", channel="lab-can")   # url, token: yukarıdaki değişkenler
```

Süzgeçler sunucuda uygulanır, `send_periodic()` sunucunun periyodik bir işi olur (bir istemci
için en fazla 256, bir hattın bütün istemcileri için 1024; fazlası `too-many` ile reddedilir),
`bitrate=`
/ `fd=` / `timing=` hattı yalnızca buna yetkiniz varsa ve çalıştırdığından farklıysa
değiştirir (yoksa açma nedeniyle başarısız olur). `state` hattı okur: `PASSIVE` sadece
dinleme demektir, asla *hata pasif* değil (`bus.link_state` denetleyicinin durumunu verir).
9 ile 15 arası bir `dlc`'si olan 8 baytlık klasik bir `Message` o DLC'yi iki yönde de taşır
(cc-len8-dlc'li bir hatta gönderilir).

İstemci olmadan, python-can'in kendi arayüzleri hatta
[ağ servisleri](#ağ-servisleri) üzerinden ulaşır:

```python
bus = can.Bus(interface="socketcand", host="lab-pc", port=29536, channel="lab-can")
bus = can.Bus(interface="slcan", channel="socket://lab-pc:3333", bitrate=500000)  # hattın hızı
```

python-can'in socketcand arayüzü yalnızca klasik CAN'dir; slcan arayüzü
`timing=can.BitTimingFd(...)` ile 2 ya da 5 Mbit/s veri hızında CAN FD yapar (hattın
çalıştığı hız: servis adaptörü asla değiştirmez).

### can-utils, ISO-TP, J1939 ve tüm SocketCAN programları (Linux)

Hattı iki yönlü olarak yerel bir vcan'e yansıtın:

```bash
sudo modprobe vcan
sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up    # mtu 72: CAN FD
ser2netweb-can attach lab-can --vcan vcan0
candump -e vcan0            # hat, hata çerçeveleriyle birlikte
cansend vcan0 123#01        # oturumunuz üzerinden gönderilir (haklarınız ve kilitler geçerlidir)
```

vcan0'da ayarlanan bit hızının bir anlamı yoktur; hattın kendi hızı
`ser2netweb-can set` ile değiştirilir. Klasik bir çerçevenin 9 ile 15 arası DLC'si iki yönde
de gider (`cansend vcan0 123#1122334455667788_C`, cc-len8-dlc çalıştıran bir hatta).

### Wireshark

```bash
ser2netweb-can pcap lab-can | wireshark -k -i -
```

Windows'ta boruyu `cmd.exe` içinde çalıştırın: Windows PowerShell 5.1 bir borudan geçen
ikili veriyi değiştirir ve Wireshark genellikle `PATH`'te değildir:

```bat
ser2netweb-can pcap lab-can | "C:\Program Files\Wireshark\Wireshark.exe" -k -i -
```

(bir PowerShell penceresinde önce `cmd` yazın) ya da `-o trace.pcapng` ile bir dosya yazıp
onu Wireshark'ta açın.

`LINKTYPE_CAN_SOCKETCAN` ve nanosaniye zaman damgalarıyla pcapng; Wireshark'ın CAN, CAN FD,
CANopen, J1939, ISO-TP/UDS çözümleyicileri uygulanır. Bir hattın pcapng servisi (port > 0)
istemci olmadan çalışır: `nc lab-pc PORT | wireshark -k -i -`. Wireshark 5
`-i TCP@host:port`'u kaldırıyor (4.6'da hâlâ var); stdin ikisiyle de çalışır.

### SavvyCAN

SavvyCAN'in socketcand bağlantısı (klasik CAN), hattın socketcand servisine: host
`lab-pc`, port 29536, hattın adı. Ya da SavvyCAN'i Linux'ta,
`ser2netweb-can attach`'ın bir vcan'i üzerinde çalıştırın. (Bağlantısı koptuktan sonra
`attach`, hattın bir saniyeden eski çerçevelerini yazmaz ve sayar; `--replay` onları da yazar.)

### cannelloni

Hattın cannelloni servisi (bkz. [Ağ servisleri](#ağ-servisleri)), bir Linux PC'de
[cannelloni](https://github.com/mguentner/cannelloni) ile, onun vcan0'ına:

```bash
# UDP: servis, hattın formunda ayarlanan eşe gönderir (burada PC'nin IP'si ve 20001 portu)
cannelloni -I vcan0 -R lab-pc -r 20000 -l 20001
# TCP: sunucu servistir
cannelloni -I vcan0 -C c -R lab-pc -r 20000
```

### slcand (Linux, standart araçlar)

```bash
sudo modprobe slcan
sudo socat pty,link=/dev/netcan0,raw tcp:lab-pc:3333 &
sudo slcand -o -c -s6 /dev/netcan0 slcan0 && sudo ip link set slcan0 up   # -s6: 500 kbit/s, hattın hızı
```

Sözde terminalin bağlantısı `/dev/` altında olmalıdır: slcand başka her yolun önüne `/dev/`
koyar. Çekirdeğin slcan'i yalnızca klasik CAN'dir.

### Kvaser CanKing (Windows)

Hat bir Kvaser sanal kanalı olarak; böylece CanKing ve diğer CANlib programları onu bir
Kvaser adaptörü olarak görür:

1. Kvaser sürücüsünü sanal kanallarıyla ve istemciyi python-can ile kurun.
2. `python -c "import can; print(can.detect_available_configs('kvaser'))"` kanalları
   listeler; aynı sanal cihazın iki kanalını seçin (bir sanal cihazın tüm kanalları tek bir
   sanal hattır).
3. `ser2netweb-can attach lab-can --kvaser-virtual 0` (sanal cihazın bir kanalı).
4. CanKing'de o cihazın **diğer** kanalını hattın bit hızıyla (ve veri hızıyla) açın ve
   hatta çıkın (go on bus).

Köprü sanal olmayan bir kanalı reddeder. CanKing'de seçilen bit hızı yalnızca sanal kanalı
ayarlar; hattın kendi hızı `ser2netweb-can set` ile değiştirilir.

### MATLAB ve diğer CANlib programları

Kvaser sanal kanallarını açabilen programlar (Kvaser sanal kanalıyla MATLAB'ın Vehicle
Network Toolbox'ı, BUSMASTER, `canOPEN_ACCEPT_VIRTUAL` ile kendi CANlib kodunuz) aynı şekilde,
yukarıdaki tablonun sınırlarıyla çalışır: bit hızı ayarları hatta hiçbir şey yapmaz, zaman
damgaları sanal kanalınkidir, hata çerçeveleri ayrıntısız gelir ve yalnızca fiziksel kanal
açan bir program özel mod ister.

### Zephyr

Zephyr'in CAN sürücü testleri (`tests/drivers/can/host`) ve CANopen flash runner'ı hattı bir
python-can yapılandırma bağlamından (configuration context) alır. Birini `~/can.conf` içine
koyun (ayrıca `~/.canrc`; Windows: `can.ini` ya da `%APPDATA%\can.ini`):

```ini
[lab]
interface = ser2netweb
channel = lab-can
url = https://lab-pc:8080
token = s2n_...
```

```bash
west twister -p <board> --device-testing --device-serial /dev/ttyACM0 -X can:lab -T tests/drivers/can/host/
west flash --runner canopen --node-id 10 --can-context lab
```

Kartın konsolu ser2netweb'in seri eşlemelerinden biri olabilir (PC'de sanal bir COM portu:
[VIRTUAL-COM.md](VIRTUAL-COM.md)). Bir program yüklemesi birçok SDO gidiş-dönüşü demektir:
yavaş bir ağda `--sdo-timeout`'u büyütün ve önce gönderme kilidini alın
(`ser2netweb-can lock lab-can --minutes 15 --note "west flash"`).

### pytest ve diğer python-can programları

Hattını python-can'in yapılandırmasından alan her şey (`can.Bus(config_context=...)`,
`CAN_INTERFACE` / `CAN_CHANNEL` / `CAN_CONFIG`, canopen, cantools, python-can ile udsoncan,
bir pytest fixture'ı) yukarıdaki bağlamı kullanır. Bit hızını kendisi
`ip link set can0 …` ile ayarlayan bir test bunu bir vcan yansısında yapamaz: bit hızını
bağlamda verin (`bitrate = 500000`), arayüz bunu yetkiniz varsa uygular; ya da
`ser2netweb-can set` kullanın.

### labgrid

labgrid'in kendi CAN kaynağı yoktur: testler hatta python-can arayüzü üzerinden ulaşır ve
hedefin seri konsolu, labgrid'in ser2net'i kullandığı gibi, RFC 2217'li bir ser2netweb
eşlemesi olabilir.

## Ağ servisleri

Her hat dört protokol sunabilir; her biri formunda açılana kadar kapalıdır, her birinin
adresi (varsayılan 127.0.0.1), portu, bağlanabilecek istemci adresleri (boş: herhangi biri),
en fazla 8 istemcisi (1 ile 64 arası) ve **İstemciler gönderebilir** ayarı (kapalı: salt
okunur; açıkken göndermek için hatta göndermenin de açık olması gerekir) vardır. Parolaları
yoktur: onları 127.0.0.1'de tutun (bir SSH tüneli) ya da istemci adreslerini belirtin. Bir
istemci, denetim kaydında ve İstemciler sekmesinde adresiyle anılan bir kişi sayılır;
gönderdiği her şey, diğer her şey gibi hattın gönderim kurallarından ve kilitlerinden geçer.

| Servis | Varsayılan port | Ne için | Notlar |
|---|---|---|---|
| socketcand | TCP 29536 | python-can'in `socketcand`'i, SavvyCAN, Kayak | raw, BCM, control ve ISO-TP modları; `< open NAME >` hattın adını, id'sini ya da adaptörünü alır; CAN FD çerçeveleri socketcand'in yeni `fdframe` / `fdsend` biçiminde (henüz bunları okuyan yayımlanmış bir istemci yok); isteğe bağlı keşif yayını (UDP 42000, 3 sn'de bir) |
| SLCAN | TCP 3333 | `socket://host:port` ile python-can'in `slcan`'i, `socat` + `slcand` | CAN FD eklentili Lawicel; `S`, `Y` ve tek deneme komutları paylaşılan adaptörü asla değiştirmez: yalnızca hattın çalıştırdığıyla eşleştiklerinde OK ile yanıtlanırlar; `O` / `L` / `C`, süzgeçler ve zaman damgaları bağlantı başınadır; hata çerçevesi yok |
| cannelloni | UDP ve/veya TCP 20000 | cannelloni | UDP ayarlanmış tek bir eşe (`IP:port`) gönderir ve başka herhangi birinden gelen datagramları atar; TCP tek bir istemci alır; ikisinde de hata çerçevesi yok |
| pcapng | TCP, ayarlanana kadar yok | `nc host port \| wireshark -k -i -` | salt okunur; bir port verilmelidir |

Windows bir sunucu bunlar için bir güvenlik duvarı kuralı ister
([WINDOWS.md](WINDOWS.md#windows-güvenlik-duvarı)). `ser2netweb-can` ve python-can arayüzü bunların
hiçbirine ihtiyaç duymaz: sunucunun kendi adresini bir token ile kullanırlar.

## Adaptörü USB/IP ile ödünç verme

**Özel mod, deneysel, Linux sunucu.** Bir operatör, hattın USB adaptörünü kendi PC'si için
süreli olarak ödünç alır; PC onu standart bir USB/IP istemcisiyle bağlar ve takılıymış gibi
kullanır (Kvaser sürücüsü, CanKing, CANlib). ser2netweb USB/IP el sıkışmasını ve
denetimleri yapar; USB trafiğini çekirdeğin `usbip-host`'u taşır ve yardımcı adaptörü ona
bağlar. Ödünç verilmişken hat durur ve "*kullanıcı* kullanıcısına *adres* adresinden *SS:DD*
saatine kadar ödünç verildi" gösterir; ödünç bitince adaptör sürücüsüne döner ve hat
ayarlarıyla yeniden başlar.

### Sunucuda

1. USB/IP drop-in'i ve çekirdek modülüyle [yardımcı](#root-yardımcısı):
   ```bash
   sudo install -d -m 0755 /etc/systemd/system/ser2netweb-helper.service.d
   sudo install -m 0644 helper-usbip.conf /etc/systemd/system/ser2netweb-helper.service.d/usbip.conf
   echo usbip-host | sudo tee /etc/modules-load.d/usbip-host.conf
   sudo modprobe usbip-host
   sudo systemctl daemon-reload && sudo systemctl restart ser2netweb-helper
   ```
   [`packaging/can/helper-usbip.conf`](../../packaging/can/helper-usbip.conf) (paketler:
   `/usr/share/doc/ser2netweb/examples/helper-usbip.conf`) yardımcının USB/IP stub'ının
   birkaç sysfs dosyasına yazmasına izin verir; o olmadan ödünç verme "Read-only file
   system" ile başarısız olur.
2. Adaptöre `/etc/ser2netweb/helper.json` içinde `VID:PID:serial` olarak izin verin (hex,
   `lsusb`'nin gösterdiği gibi; yalnızca `VID:PID` o türden her birine izin verir):
   ```json
   {"can": [{"interface": "can0"}], "usb": ["0bfd:0117:012345"]}
   ```
   Yardımcı, izin listesindeki bir cihazı ödünç olmadan `usbip-host`'a bağlı bulursa
   (başlarken ve çalışırken) geri alır: böyle bir cihazı başka bir `usbipd` ile
   paylaşmayın. Ödünç verme portunda başka hiçbir şey dinlememelidir
   (`ss -ltnp | grep 3240`).
3. Hattın formunda, **Adaptörü ödünç verme (USB/IP)**: **Ödünç verilebilir**, dinlenecek
   adres (`0.0.0.0` ya da LAN adresi; 127.0.0.1 yalnızca bir SSH tüneliyle çalışır), port
   3240, en uzun ödünç süresi (240 dakika), bağlanabilecek istemci adresleri.
   *Diğer ödünç ayarları*: bir ödüncün, bağlantı koptuktan sonra istemcisinin geri gelmesini
   ne kadar bekleyeceği (60 sn) ve bir bağlamanın ser2netweb üzerinden alınmış bir ödünç
   isteyip istemediği (açık; kapalı: kimse almamışken izinli her adres bağlanabilir).
   Ödünç verilecek adaptör, izin listesindeki USB cihazlarından hattın USB portundaki, yoksa
   onun USB seri numarasına sahip olan, yoksa arayüzünün arkasındaki cihazdır.
4. Bir ödünç alın: hattın **Ödünç** sekmesi (tarayıcının adresi için) ya da
   `{"minutes": 30}` ile `POST /api/v1/can/buses/{id}/lend` (başka bir adres için
   `"client": "IP"` ile). Yanıt ve sekme, komutları ödüncün kendi bus id'siyle verir
   (cihazın USB bus id'si ve rastgele bir kısım, `1-2.k3f9a2x7q8m4`). Ödünç almak hattı
   hemen durdurur: kullanıcılarının bağlantısı kesilir.

### Linux istemcisi

Root, `usbip` aracı (Ubuntu: `linux-tools-$(uname -r)`; Debian, Fedora, Arch: `usbip`
paketi) ve adaptörü tanıyan bir çekirdek (Leaf v3 için 6.9 ya da sonrası: sürücü artık PC'de
çalışır):

```bash
sudo modprobe vhci-hcd
sudo usbip list -r lab-pc                        # ödüncün cihazı, yalnızca sizin adresiniz için
sudo usbip attach -r lab-pc -b 1-2.k3f9a2x7q8m4  # başka bir port için attach'tan önce --tcp-port N ekleyin
ip -details link show                            # adaptör artık yerel bir can0
sudo ip link set can0 type can bitrate 500000 && sudo ip link set can0 up   # kurmak size kalmış
sudo usbip port                                  # üzerinde olduğu port, sonra geri vermek için:
sudo usbip detach -p <port>
```

### Windows istemcisi (usbip-win2)

1. [usbip-win2](https://github.com/vadimgrn/usbip-win2)'yi sürüm sayfasından (releases)
   kurun (Windows 10 1903 ya da sonrası, imzalı sürücüler), Kvaser sürücüsünü de.
2. PowerShell'de (usbip-win2 0.9.8 yönetici hakları olmadan bağlar; kurulumdan önce açılmış
   bir komut isteminin PATH'inde `usbip.exe` yoktur, tam yol bu yüzden):
   ```powershell
   & "C:\Program Files\USBip\usbip.exe" attach -r lab-pc -b 1-2.k3f9a2x7q8m4
   ```
   (başka bir port için `… usbip.exe" --tcp-port N attach …`). Leaf, Aygıt Yöneticisi'nde
   Kvaser sürücüsüyle görünür; CanKing onu yerel bir adaptör olarak açar. CANlib kanallarını
   yeniden numaralar: ödünç alınan Leaf bir numara alır ve ondan sonrakiler kayar, bu yüzden
   Kvaser kanallarını seri numarasıyla seçin (sanal olanları `0:N` ile, bkz. adaptör listesi).
3. Geri verin: `usbip.exe port`, sonra `usbip.exe detach -p 1` (gösterdiği port).
   usbip-win2 bağlantı koptuğunda kendiliğinden yeniden bağlanır: kablonun kısa süre
   çekilmesi ödüncün yeniden bağlanma süresi (varsayılan 60 sn) içinde kendiliğinden düzelir.
   Ödünç bitince (sunucudan geri verildi, süresi doldu) bu denemeleri `usbip.exe attach -r lab-pc
   -b <bus id> --stop` ile durdurun; o zamana kadar sunucu onları reddeder ve dakikada bir
   günlüğe yazar.

### Ödünç bittiğinde

Ödünç, sahibi ya da bir yönetici onu geri verdiğinde (Ödünç sekmesi, `DELETE
/api/v1/can/buses/{id}/lend`), süresi dolduğunda, PC bağlantıyı ayırıp yeniden bağlanma
süresi içinde yeniden bağlanmadığında (usbip-win2 kısa bir ağ aksamasından sonra
kendiliğinden yeniden bağlanır), adaptör çıkarıldığında hemen ve ödünç verme kapatıldığında
ya da hat silindiğinde biter. Bir ödünç, sahibi onu artık tutamaz olduğunda da bir saniye
içinde biter: kişisel erişim token'ıyla alınmış bir ödünç, o token artık çalışmadığında
(iptal edildi, süresi doldu, hesabı silindi ya da oturum açamıyor, *Erişim token'ları*
altında hesapların token'ları kapatıldı) ya da operatörün altında bir rolle çalıştığında;
web arayüzünde alınmış bir ödünç, hesabı silindiğinde, oturum açamadığında ya da operatörün
altına düştüğünde. Böyle bir ödüncü onu en son uzatan tutar (başka bir token ya da web
arayüzü), ödünç asla token'ının bitiş zamanını geçmez (bitişi bunu söyler) ve bunlardan
kaydedilemeyen bir değişiklik hiçbir şeyi bitirmez; denetim kaydı token'ı adlandırır.
Bağlantıyı ayırmadan kaybolan bir PC, bağlantının keepalive'ı ile yaklaşık 30 saniye içinde
fark edilir ve yeniden bağlanma süresi o andan başlar. Yardımcı, ser2netweb yeniden başlarken
bağlı bir ödüncü tutar ve ser2netweb onu yeniden devralır (hangi token'la alındığını
bilmeden: bir hesabın ödüncü o zaman, web arayüzündekiler gibi hesabını izler); hiç
bağlanmamış bir ödünç yeniden başlatmada kaybolur. Sunucunun saati ayarlanınca ödünç yine
alındığı dakika kadar sürer, gösterilen bitişi de onunla kayar.

### Güvenlik

USB/IP'de **şifreleme ve kimlik doğrulama yoktur**: bağlandıktan sonra PC sunucudaki çekirdek
koduyla konuşur. Ödünç bir bağlamayı onun adresine ve zamanına bağlar ve bus id'si diğer
adresleri dışarıda tutar, ama o id ağda görülebilir. Yalnızca LAN'daki güvenilir makinelere
ya da bir SSH tüneli üzerinden ödünç verin: 127.0.0.1'de `lend`, 127.0.0.1 için ödünç (REST
isteğinde `"client": "127.0.0.1"`), sonra PC'de `ssh -L 3240:127.0.0.1:3240 lab-pc` ve
`usbip attach -r 127.0.0.1 -b …`.

**Ödünç üzerinden firmware güncellemesi desteklenmez**: güncelleme sırasında yeniden tanıtılan
(re-enumerate) bir adaptör yarı yolda sunucunun kendi sürücüsüne düşebilir. Bunun için onu
PC'ye takın.

## Teşhis, bit zamanlaması ve sürücü testleri

![Hattında yalnız olan bir düğümün Teşhis sekmesi: çerçevelerini kimse onaylamıyor](../screenshots/tr/can-05-diagnosis.png)

- **Teşhis** (sekme, `GET .../diagnosis`): durum, sayaçlar, hata çerçeveleri, gönderme yolu,
  kayıplar ve kimlikler üzerine kurallar, ne denenebileceğiyle: kimse onaylamıyor, yalnız
  düğüm, sadece dinleyen bir eş, farklı bit hızları, CAN FD hattında klasik bir düğüm,
  gönderme yolunda takılan çerçeveler, bus-off ve bus-off döngüleri, hata pasif, hat
  hataları, adaptörde, bilgisayarda ya da tek bir istemcide kaybolan çerçeveler, yoğun bir
  hat, duran ya da gelip giden kimlikler, uygulanmayan ayarlar, açık bir test modu
  (loopback, presume-ack); ve son dakika yeniden temiz olunca, ondan önceki dakikaların
  sorunu (aralıklı bir arıza).
- **Sağlık raporu** (Teşhis sekmesinde, `GET /api/v1/can/health` ve başlangıç günlüğü):
  Leaf v3'ün istediği 6.9'a karşı çekirdek, CAN modülleri, modprobe kara listeleri (Kvaser'in
  linuxcan'i), USB adaptörleri ve sürücüleri, CAN soketlerinin açılıp açılamayacağı,
  yardımcı; Windows'ta python-can.
- **Bit zamanlaması** (sekme, `/can/bittiming`, `GET /api/v1/can/bittiming`): Kvaser
  adaptörleri (ya da adaptörün kendisinin bildirdiği sınırlar) ve STM32 bxCAN ve FDCAN, NXP
  FlexCAN, MCP2515, SJA1000, ESP32 TWAI için: bir bit hızı için her geçerli ayar, örnekleme
  noktası ve hatasıyla, en iyisi, CAN FD veri evresi, iki yönde yazmaç değerleri ve Linux'un
  kendisinin ne seçeceği. 1 Mbit/s üstündeki bir veri evresi için verici gecikme
  dengelemesinin açık olması gerektiğini söyler ve `tdco` önerir: CAN saat periyodu
  cinsinden veri örnekleme noktası (denetleyicinin ya da adaptörün sınırı içinde); veri ön
  bölücüsü 2'den büyükse, yani TDC'nin çalışmadığı yerde, uyarır. Bir hattın sekmesinde
  sonuç iki yolla uygulanabilir, her biri hattın ayarlarında canlı bir değişikliktir: *Hat
  çalışırken uygula* onu hattı yeniden başlatmadan çalışan adaptöre hemen ayarlar, böylece
  istemcileri bağlı kalır (`PUT .../settings`; yöneticiler ve hattın izin verdiği yerde
  operatörler); *Uygula ve hattı yeniden başlat* ise onu formun **Uygula**'sı gibi hattın
  ayarlarına koyar, ardından hat onunla yeniden başlar ve istemcilerinin bağlantısı kesilir
  (hattın `PATCH`'i; yöneticiler). İkisi de onunla birlikte auto modda TDC alabilir. **Bit
  hızı taraması** her yaygın hızda dinler ve diğer düğümlerin kullandığını bulur (ayarları
  değiştirme hakkı ve Linux'ta yardımcı ister).
- **Sürücü test araçları** (Araçlar sekmesi, `POST .../jobs`), her biri onu başlatan kişinin
  bir işi, hattın gönderim kuralları üzerinden: `canfdtest` (can-utils'in
  `canfdtest -g`'siyle uyumlu bir host), `sequence` (sayaç denetimi), `id-sweep` (kabul
  süzgeçleri), `generator` (cangen benzeri yük, hedef bir hat yükü, DLC 9..15),
  `timing-matrix` (sırayla bit zamanlamaları, sonra geri yüklenir; her CAN FD adımında TDC
  sürücüye bırakılır), `latency` (adaptörün saatiyle istekten yanıta; adaptör gönderdiğini
  onaylamıyorsa tahmini), `expect` (bayt bayt beklenen çerçeveler, bir kayıt dosyasının ilk
  10 000'i de; sonuç `missing`, `different`, `extra` ve `timing` listelerinin her birinde ilk
  200 kaydı verir, tam sayılar `missing_count`, `different_count`, `extra_count` ve
  `timing_count` alanlarındadır; uyarım yoksa
  zamanlar tutan ilk çerçeveden sayılır), `responder` (tetiklenen ve
  uzak isteğe verilen yanıtlar), `bitrate-scan`. İstenen sayıya ulaşmadan biten bir
  `canfdtest` ya da `sequence` karar vermez, kaç çerçevenin eksik olduğunu söyler.

![Bit zamanlaması sekmesi: 500 kbit/s ve 2 Mbit/s CAN FD veri evresi için ayarlar, TDC ile](../screenshots/tr/can-06-bit-timing.png)

## Sinyaller, rest-bus simülasyonu, alarmlar, MQTT

![Sinyaller sekmesi: bağlı bir DBC, çözülmüş değerler ve iki grafik](../screenshots/tr/can-04-signals.png)

- **Veritabanları ve sinyaller.** Yöneticiler bir hatta DBC dosyaları (cantools ile ARXML, KCD
  ve SYM) bağlar, her biri 16 MB'a kadar en fazla 16 tane (Sinyaller sekmesi,
  `PUT .../databases/{name}`). Bir dosya saklanmadan önce zaman ve bellek sınırları olan ayrı
  bir süreçte ayrıştırılır. Hattın çerçeveleri sonra canlı çözülür (değerler, birimler, değer
  adları, en küçük ve en büyük, grafikler için kısa bir geçmiş; grafiklerde bir artı imleci
  en yakın değeri ve en son değerden ne kadar önce geldiğini gösterir, *son değerden 6.0 sn
  önce*: imlecin altında ya da odaklanmış bir grafikte klavyeden ← → Home End ile, Escape
  onu gizler), trace'teki bir çerçeve sinyallerini gösterir ve operatörler sinyal
  değerleriyle bir mesaj gönderir; dönen sayaçlar ve sağlama toplamları (XOR, CRC-8 SAE
  J1850, CRC-8 AUTOSAR, toplam) hattın E2E kurallarından doldurulur. Çoğullanmış
  (multiplexed) bir mesajın görülen her sayfasının son değerleri listelenir; gönderilen bir
  değer bulunduğu sayfayı kendisi seçer, bu mümkün değilse gereken çoğullayıcı değeri
  belirtilerek reddedilir.
- **Rest-bus simülasyonu** (Simülasyon sekmesi, `.../restbus`): veritabanlarının seçilen
  düğümlerini canlandırır: mesajları çevrim sürelerinde, değerler canlı değiştirilebilir,
  sayaçlar ve sağlama toplamları doldurulur; onu başlatan operatörün tek bir işidir, hattın
  yük tavanının üstünde bekletilir, hat gönderemezken reddedilir. `signals.autostart` onu
  hatla birlikte ya da hat gönderebilir olur olmaz (gönderme açıldı, bir kilit bırakıldı)
  başlatır, bir kişi durdurmadıysa; arada seçilen başka düğümler onu yeniden başlatır. Canlı
  verilen değerler bir kişi simülasyonu durdurana kadar geçerlidir: sonraki başlatma
  başlangıç değerleriyle başlar.
- **Alarmlar** (formun *Alarmlar* bölümü): bus-off, hata pasif, sessiz bir hat, eksik bir
  kimlik, bir sinyalin bir sınırın üstünde, altında, bir aralığın dışında, içinde, bir değere
  eşit olması ya da değişmesi, hata çerçevesi oranı; gecikmeler, histerezis ve dakika başına
  bir üst sınırla. Adaptör kimse bakmadan önce kendiliğinden yeniden başlamış olsa da bir
  bus-off sayılır (gecikme verilmediyse). Günlüğe yazılırlar ve *CAN hattı alarmı* ile *CAN hattı alarmı geçti*
  bildirimleri olarak gönderilirler (Ayarlar → Bildirimler, *CAN hatları* altında;
  işaretlenene kadar kapalı). Bildirilen bir alarmın bitişi de bildirilir: sınırları
  değiştirilirken ve hat yeniden başlarken alarm sürer; kuralı silinince ya da alarmlar
  kapatılınca bittiği bildirilir. Hattı kapatmak ya da silmek bir bildirim göndermez: yeniden
  açılan hat, bu arada ser2netweb yeniden başlatılmadıysa, süren alarmlarıyla devam eder.
- **MQTT ve Sparkplug B** (formun *MQTT* bölümü, paho-mqtt ister): çerçeveler
  (`<base>/frames/<id>` ya da `<base>/frames` üzerinde toplu), çözülmüş sinyaller
  (`<base>/signals/<message>/<signal>`, `signals_ms` başına en çok bir kez: en son değerler,
  çoğullanmış bir mesajın her sayfasınınkiler; 0: 50 ms'de bir), hattın durumu (`<base>/bus`, retained) ve
  *commands* ile `<base>/send` üzerinden gönderilecek çerçeveler (`<base>/send/result`
  üzerinde yanıtlanır, gönderim kurallarından geçer); ya da her mesaj için bir cihazla bir
  Sparkplug B edge düğümü olarak hat. Yüklemeden, bağlamadan ya da hat başladıktan hemen
  sonra gelen ve bir mesajın adını veren bir komut (`<base>/send` üzerinde ya da bir DCMD)
  veritabanları okunana kadar en çok 10 saniye bekler, sonra her zamanki gibi işlenir;
  ondan sonra gelen komutlar onun arkasında bekler ve geldikleri sırayla gönderilir (en çok
  500 komut; fazlası reddedilir). Gönderilecek bir çerçevede REST API'deki gibi `id` ve `data`
  metin, `fd`, `brs` ve `rtr` ise true ya da false olmalıdır; `id` ya da `data` olarak verilen
  bir tam sayının rakamları hex okunur (`123`, `0x123` demektir) ve bu, log'a bir kez yazılır.
  Yavaş bir broker
  bağlantısının yetişemediği çerçeveler, en eskisinden başlanarak atılır ve sayılır (hattın
  durumunda ve `<base>/bus` içinde `frames_dropped`). Broker'a ulaşılamazken çerçeveler QoS
  0'da atılır ve sayılır; QoS 1 ve 2'de sınırlı sayıda çerçeve sonraki bağlantı için
  saklanır, fazlası atılır ve sayılır. MQTT parolaları API'nin hiçbir yanıtında yer almaz.
  Bağlantı ayarları bir eşlemenin MQTT'sininkilerle aynıdır:
  [MODBUS-MQTT.md](MODBUS-MQTT.md).

## Kayıt

Bir hattın **Kayıt** sekmesi (herkes) sunucudaki dosyalarını listeler, sunucunun hattan
tuttuğunu dışa aktarır ve (operatörler) yakalama kurar; yöneticiler sürekli iz kaydını orada
açıp kapatır. **Oynatma** sekmesi (operatörler) bir kayıt dosyasını hatta oynatır ve
`/can/timeline` (operatörler; CAN sayfasında ve Kayıt sekmesinde *Seri + CAN zaman
çizelgesi*) CAN hatlarını ve seri konsolları tek bir zaman çizelgesine koyar.

**Dosyalar.** Bir hattın her kaydı, veri dizinindeki `traces/can/` içinde bir dosyadır,
`<bus id>-<name>-<UTC time>[-n].<ext>[.gz]`: candump (`.log`), Vector ASC, CSV, PEAK TRC,
pcapng ve python-can kuruluysa Vector BLF; BLF dışında hepsi gzip ile sıkıştırılabilir.
Sekme her birini biçimi, boyutu, son yazılma zamanı ve *yazılıyor* ile gösterir; herkes bir
tanesini indirebilir (o anki hâliyle, yazılmakta olanı da; denetim kaydına yazılır),
operatörler siler (yazılmakta olanı değil: önce kaydını durdurun). Hat silinince onunla
giderler ve eşlemelerin trace temizliği onlara dokunmaz. **Saklama süresi**, bir hattın tüm
kayıtları için birlikte, saatte bir (ve sürekli iz kaydının her yeni dosyasında):
`record.keep_days`'ten eski dosyalar gider (0: Ayarlar'daki trace saklama süresi), sonra
`record.keep_mb`'tan (varsayılan 1024 MB; 0: sınır yok) fazla yer kapladıkları sürece en
eskiler; yazılan ya da oynatılan dosyalar kalır. Trace'lerin boş alan tabanının altında bir
kayıt duraklar ve yer açılınca yeni bir dosyada devam eder. Saat geri alındığında ASC, TRC
ya da BLF kaydı yeni bir dosyada sürer (bunlarda zamanlar dosyanın ilk çerçevesinden sayılır).

**Kayıp asla sessiz kalmaz.** Bir kayıt hattı kendine ait bir oturumla okur; zamanında
alamadığı çerçeveler sonradan halka tampondan okunur, halkanın artık tutmadığı sayılır
(yakalamanın *lost* değeri) ve biçimin yorum satırları varsa dosyaya yorum olarak yazılır
(candump `#`, ASC `//`, TRC `;`, pcapng; CSV ya da BLF değil).

**Kara kutu.** Sunucunun hattan tuttuğu — en yeni `record.ring_frames` çerçeve, formun
*Saklanan son çerçeveler* ayarı (100 000) — bir kayıt dosyası olarak: hepsi, son saniyeler ya
da bir sıra numarası aralığı; yalnızca bazı kimlikler (`100-1FF, 7DF,
18DA0000x-18DAFFFFx`) ya da onlar dışındakilerin hepsi; hata çerçeveleri, alınan ve
gönderilen çerçeveler açık ya da kapalı; gzip; *python-can için* (ham DLC'siz ve yorumsuz
candump, python-can'in CSV sütunları; python-can 4.6'nın okuyucuları için). *İndir* herkes
içindir; *Sunucuda dosya olarak sakla* (operatörler) onu hattın kayıtlarından biri yapar.

**Yakalamalar** (operatörler) sunucuda, onları kuran kişi olarak çalışır, sayfa kapalıyken
de. Birini başlatan: hiçbir şey (hemen), bir çerçeve (bir kimlik, bir maskeyle, ve başladığı
veri, bir maskeyle), bir hata çerçevesi (bazı sınıflardan ya da herhangi biri), hat
durumunun değişmesi (hata uyarısına, hata pasife, bus-off'a, yeniden hata etkine ya da
herhangi birine), bir sinyalin değeri (bir veritabanıyla: üstünde, en az, altında, en
fazla, eşittir, değildir, içinde, dışında, şundan fazla değişir), bir seri konsoldaki bir
metin (bir eşleme: düz metin ya da düzenli ifade; cihazın gönderdiğinde, ona gönderilende
ya da ikisinde; cihaza gönderilende bulunan bir metnin yalnızca deseni yazılır, çünkü bir
hattın yakalamalarını ve logunu viewer'lar da görür; deneme metinlerinde çok uzun süren bir
düzenli ifade kabul edilmez) ya da *Şimdi tetikle* (`POST .../captures/{job}/fire`). Sonra tetikleyiciden
önceki saniyeleri, halkadan ulaşabildiği kadar geriye giderek (dosya daha azı olduğunda
bunu söyler), ve sonraki saniyeleri yazar; ya da onu bitiren bir şeyle (aynı türlerden), o
şeye kadar ve ondan sonraki saniyeleri; ikisi de yoksa *Durdur*'a kadar. Sınırlar:
varsayılan olarak en fazla bir gün (`max_s`) ve 1024 MB (`max_mb`), tetikleyicinin ne kadar
bekleneceği (`arm_timeout_s`), birkaç MB ya da dakika sonra yeni bir dosya, bir kimlik
süzgeci. Bir yakalama bir kez kurulur; sonraki olay için bir tane daha kurun. Yakalamalar,
sunucuda saklanan dışa aktarmalar ve oynatmalar hattın işleridir: bir hatta, Araçlar
sekmesininkilerle birlikte aynı anda en fazla 4 tanesi çalışır; bitenler bir saat
listelenir. Yalnızca birini başlatan kişi ya da bir yönetici onu tetikler ya da durdurur.

**Sürekli iz kaydı** (yöneticiler; Kayıt sekmesi ya da `{"record": {"trace": true, ...}}`
ile `PATCH /api/v1/can/buses/{id}`): hat çalışırken hattın her çerçevesi; `rotate_mb` (64) ya
da `rotate_minutes` (60; 0: yalnızca boyuta göre) sonra yeni bir dosya, `format` (candump)
biçiminde, `gzip` ile, yukarıdaki gibi saklanır. Varsayılan olarak kapalıdır; onu açıp
kapatmak ya da ayarlarını değiştirmek hattı yeniden başlatmaz (yalnızca *Saklanan son
çerçeveler* başlatır).

**Oynatma** (operatörler): hattın bir kaydı ya da bilgisayarınızdan bir kayıt dosyası
(candump, ASC, CSV, TRC, pcapng, pcap, BLF, `.gz` de; 256 MB'a kadar, sunucuya akıtılır ve
oynatma bitince silinir), dosyanın zamanlarında, onu başlatan kişi olarak, hattın gönderim
kuralları ve kilitleri üzerinden gönderilir: hat gönderemiyorsa reddedilir (çalışmıyor,
sadece dinliyor, gönderme kapalı, başka birinin gönderme kilidi), bu durum değişince biter;
tek başına reddedilen bir çerçeve (hattın gönderemeyeceği bir kimlik, hız sınırı) sayılır ve
atlanır; dosyanın hata çerçeveleri asla gönderilmez, okunamayan satırlar sayılır. Başlatan
kişi artık gönderemiyorsa da (token iptal edildi, hesap silindi ya da operatörün altına
indi) biter; gönderen her iş böyledir. Hız 0,01 ile 1000 arası, turlar (0:
durdurulana kadar), başlangıç ve bitiş (dosyanın saniyeleri), yalnızca bazı kimlikler ya da
onlar dışındakilerin hepsi, *Başka bir ID ile gönder* (`123=456, 18DAF110x=7E0`), yalnızca
dosyada alınmış ya da gönderilmiş olarak geçen çerçeveler, birkaç hattı olan bir dosyanın
tek bir hattı, dosyanın zamanları yerine sabit bir aralık ya da hattın alabildiği kadar
hızlı (`asap`: dosyanın zamanları yok sayılır), turlar arası bir bekleme; adım modu
(*Sonraki çerçeve* ile bir çerçeve), duraklat, sürdür, durdur. Hattın trafik geçmişinin bir
zaman aralığı ya da bir oturumu da aynı şekilde oynatılır
([Trafik geçmişi](#trafik-geçmişi)). Çerçeveler mutlak zamanlarda gider (gecikmeler asla
birikmez); kart kaçının gittiğini, kaçının geciktiğini ve zamanlarından ne kadar sonra hatta
olduklarını gösterir. Hattın alabileceğinden hızlı bir dosya (yüksek bir hız, daha düşük bir
bit hızı) geç, hattın hızında gider: bu yüzden hiçbir çerçeve atılmaz. Hâlâ yazılan bir
kaydın, oynatma başladığında dosyada olan kadarı oynatılır (sıkıştırılmış ya da BLF bir
kayıt ancak dosyası kapandıktan sonra oynatılabilir). Açıldığında 4 MB'tan
büyük olan bir BLF kabı dosyayı orada bitirir (hiçbir araç böylesini yazmaz: bu bir
sıkıştırma bombasıdır).

**Seri + CAN zaman çizelgesi** (operatörler: bir seri cihaza gönderileni de gösterir, bir
viewer'ın konsolu göstermez): CAN hatları ve seri eşlemeler zaman sırasıyla tek bir listede,
her satır kaynağıyla; hattın bir veritabanı varsa bir CAN satırı mesajını ve ilk
sinyallerini, bir seri satır metni gösterir. *Çapraz tetikleyiciler*: bir seri konsoldaki
bir metin (`HardFault`, `ASSERT`; düz ya da düzenli ifade) CAN tarafını işaretler ve bir
hattın (ya da zaman çizelgesinin her hattının) tetikleme zamanı metnin anı olan bir
yakalamasını başlatabilir, böylece yakalamada metinden önceki çerçeveler de olur; bir CAN
çerçevesi, hata çerçevesi ya da hat durumu seri tarafı işaretler ve isteğe bağlı olarak
eşlemelerin trace dosyaları yazılırken onlara bir not ekler. Bir tetikleyici varsayılan
olarak saniyede en fazla bir kez ateşlenir. Bir zaman çizelgesi en yeni 100 000 öğesini ya
da 16 MB'ı tutar, bu da yaklaşık 30 000 CAN çerçevesidir (`max_mb`, en çok 512; en eskiler
gider, sayılır), en fazla bir gün çalışır ve durdurulduktan sonra kaldırılana kadar okunabilir
kalır (sunucu son bitenleri bir gün tutar). Bir kullanıcının aynı anda 4, hepsinin birlikte 16
zaman çizelgesi çalışabilir. *Şu biçimde kaydet*
tuttuğunu (ya da bir zaman penceresini, bir kaynağı) metin, CSV ya da JSON olarak dışa
aktarır.

**Bir PC'den:** `ser2netweb-can dump` bir candump kaydı, `ser2netweb-can pcap -o FILE` bir
pcapng dosyası yazar ve `GET /api/v1/can/buses/{id}/pcap` her token için canlı bir pcapng
akışıdır (`curl -sN -H "Authorization: Bearer $TOKEN" URL | wireshark -k -i -`).

**REST** (`features` içinde `can-record`): `GET /api/v1/can/buses/{id}/recordings` (dosyalar, sürekli
iz kaydının durumu, ayarlar), `GET`/`DELETE .../recordings/{name}`, `DELETE .../recordings`
(yazılanlar dışında hepsi),
`GET .../ring?format=&gzip=&last_s=&after_seq= &until_seq=&ids=&exclude=&errors=&rx=&tx=&python_can=`
(bir indirme; `X-Frames` kaç çerçeve olduğunu söyler), `POST .../recordings` (halkayı dosya
olarak sakla; operator token'ları); `GET`/`POST .../captures`, `GET .../captures/{job}`,
`POST .../captures/{job}/fire`, `.../stop`; `GET`/`POST .../replays` (JSON
`{"file": a recording, "speed": 2, ...}` ya da `"asap": true`, ya da kayıt dosyasının kendisi
gövde olarak, `?name=trace.log.gz&speed=2&loops=0&remap=123=456` ile),
`POST .../replays/history` ve `GET .../replays/history/preview` (hattın trafik geçmişi),
`GET .../replays/{job}`, `POST .../replays/{job}/pause`, `resume`, `step` (`{"count": n}`),
`step-mode` (`{"on": true}`), `stop`; `GET`/`POST /api/v1/can/timelines`,
`GET`/`DELETE /api/v1/can/timelines/{id}`, `POST .../stop`, `GET .../items?after=SEQ`,
`GET .../export?format=text|csv|json` (yalnızca operator token'ları, okumak için de).

## Trafik geçmişi

Her CAN hattı, her eşleme gibi bir **trafik geçmişi** tutar (varsayılan olarak açık, hat
başına 100 MB, veri dizininin `history/c-<bus id>/` klasöründe sınırlı, döngüsel bir depo;
boyutlar, kapatma ve silme bir yöneticinin işidir: Ayarlar → Trafik geçmişi'nde ve hattın
Geçmiş sekmesinde). Sizin başlattığınız bir kayıt değildir: hattın taşıdığı ve üzerinde kimin
ne yaptığıdır, her zaman, boyutun tuttuğu en eski segmente kadar geriye. Bir CAN hattının
geçmişinde neler vardır:

- **Hattın ilettiği her çerçeve**: diğer düğümlerin çerçeveleri, hata çerçeveleri ve bu
  bilgisayarın diğer programlarının adaptör üzerinden gönderdiği çerçeveler (kimlik, FD /
  BRS / ESI bayrakları, veri ve adaptör tarafının zaman damgasıyla bir `CAN_RX` kaydı).
- **Bir oturumun gönderdiği her çerçeve**, oturumuyla ve akıbetiyle: `ok` (hattaydı; zamanı
  gönderimin tamamlandığı andır), `refused` (gönderim kuralları hayır dedi: gönderme kapalı,
  sadece dinleme, başka birinin gönderme kilidi, hattın gönderemeyeceği bir kimlik, hız sınırı,
  ...), `expired` (süresi içinde gönderilmedi), `failed` (bir bus-off, boşaltma, yeniden
  başlatma ya da adaptör kaybı sırasında yoldaydı ya da oturumu kapanırken hâlâ kuyruktaydı).
  Periyodik çerçeveler oturumlarının çerçeveleridir, başarısız olan vuruşlar da. Çerçeveleri
  hâlâ adaptördeyken kapanan bir oturum onları tutar: gittiklerinde onun altında kaydedilirler
  ve oturumun kapanışı onlardan sonra gelir (onları en fazla 1 sn bekler, bu yüzden oturumun
  bir görünümü, oturum bittikten sonraki bir saniyeye kadar hat trafiğini gösterebilir; daha da
  geç giden bir çerçeve, kapanışından sonra da olsa yine onundur). İstemcisinin kapanıştan
  sonra gönderdiği çerçeveler kaydedilmez. Retler oturum başına saniyede 20'ye kadar tek tek
  kaydedilir; ötesini bir `tx-refused` olayı sayar (ret türüne göre, ilk ve son kimlikle),
  böylece gönderme izni olmayan bir istemci geçmişi dolduramaz. Gönderme doğrulaması olmayan
  bir adaptörde (Kvaser ve sanal olan dışındaki python-can arayüzleri; `adapter` olayı
  `confirms_tx: false` der) `ok`, çerçevenin adaptöre verildiği ve hatta kaplayacağı sürenin
  geçtiği anlamına gelir: bir düğümün onu onaylayıp onaylamadığı bilinmez.
- **Oturumlar**: hattı kullanan her web sayfası, REST çağrısı, yerleşik akış, socketcand /
  SLCAN / cannelloni / pcapng istemcisi, MQTT köprüsü ve iş (oynatmalar, yakalamalar,
  sürücü testleri): türü, kullanıcısı (hesap ya da token adı), rolü, adresi ve gönderip
  gönderemeyeceği, ne zaman açılıp kapandığı, neden ve giren ve çıkan, reddedilen (ret
  türüne göre), süresi dolan ve başarısız olan çerçeveleri. Kimin gönderdiği denetim kaydında
  da vardır: hemen bir `can_send` kaydı, sonra kullanıcı ve adres başına dakikada bir, o
  zamandan beri gönderilen çerçeve sayısıyla.
- **Hatta ne olduğu**, her biri, bir kişi yaptıysa kimin yaptığıyla ve olduğu zamanla:
  başlatıldı ve durduruldu, adaptör açıldı, kayboldu ya da hata verdi, hat durumu (hata etkin,
  hata uyarısı, hata pasif, bus-off) ve denetleyicinin bus-off sonrası yeniden başlamaları,
  sayfadan istenen bir yeniden başlatma, ayarlanan bit zamanlaması ve modlar (istenen,
  adaptörün çalıştırdığı, uyarı), alınan, bırakılan ve süresi dolan gönderme ve ayar kilitleri,
  bir boşaltma, yakıp söndürülen LED, adaptörün USB/IP üzerinden başlayan, uzatılan ve biten
  bir ödüncü, başlayan ve biten oynatmalar, yakalamalar, dışa aktarmalar, sürücü testleri ve
  rest-bus simülasyonu ve canlı ayarlar: hat oluşturuldu, değiştirildi (hangi bölümler),
  başlatıldı, durduruldu, yeniden başlatıldı, silindi, periyodik bir çerçeve ya da bir
  veritabanı eklendi ya da kaldırıldı, varsayılan olarak kaydedildi, varsayılana döndürüldü.
  Bir kişi, hattın oturumlarının adlandırdığı gibi adlandırılır (bir hesap,
  `api-token:<name>`), varsa kullandığı kişisel erişim token'ıyla.

**Kayıp asla sessiz kalmaz.** Hub geçmiş için yalnızca kuyruğa ekler (okuyucu iş parçacığı
onun için başka hiçbir şey yapmaz). O kuyruk (100 000 çerçeve, geçmişin belleğini
bekleyenlerle birlikte) dolduğunda, sığmayan çerçeveler halka tampon hâlâ onları tutuyorsa
sonradan oradan alınır; artık tutmadığı, çerçeve sayısı
ve sıra numaralarıyla bir *boşluk* kaydı olur. Çekirdeğin ya da adaptörün, ser2netweb onları
görmeden düşürdüğü çerçeveler (dolu bir soket tamponu, bir adaptör taşması) de bir
boşluktur; geçmişin yazıcılarının tutamadığı trafik de (disk, tüm hatların paylaştığı bellek
bütçesi). Geçmiş sekmesi boşlukları oldukları yerde gösterir.

**Maliyeti.** vcan üzerinde sabit hızda bir gönderici, hattın kendine ait 10 ms'de bir
gönderilen periyodik bir çerçevesi ve açılıp kapanan oturumlarla ölçüldü (paylaşılan 6
çekirdekli bir masaüstü, geçmiş açık ve kapalı, `tests/can/test_can_history_load.py`):
1 Mbit/s tam yükte (saniyede 8 baytlık 9000 klasik çerçeve, 30 sn) her çerçeve kaydedildi,
diske yaklaşık 56 KB/s gitti (çerçeve başına 6,3 bayt, 3 : 1 sıkıştırılmış) ve ser2netweb
bir CPU çekirdeğinin yaklaşık %6 fazlasını kullandı. ser2netweb'in kendisi gönderdiğinde
(bir oturumdan saniyede 9000 çerçeve) her yankı kaydedildi ve geçmişin kuyruğu en çok 450
ile 700 çerçeveye çıktı (17 çalıştırma). Geçmişin iş parçacıkları, yetiştikleri sürece
(geride kaldıklarında değil) kendi CPU zamanlarının yaklaşık bir milisaniyesinden sonra
GIL'i bırakır; tek bir adımları (bir bloğun sıkıştırılması, bir çöp toplama) yine de birkaç
milisaniye sürebilir, yüklü bir bilgisayarda daha fazla. Bir çerçevenin bir oturuma ulaşma
süresi bilgisayarın ne kadar meşgul olduğuna bağlıdır: medyanda geçmişle ve geçmişsiz
aynıydı (yaklaşık 0,5 ms); 99. yüzdelik dilim yüklü bir makinede çalıştırmadan çalıştırmaya,
geçmişin onu değiştirdiğinden çok daha fazla değişti (birkaç milisaniyeden yüz milisaniyenin
üstüne, geçmişle ya da geçmişsiz) ve çok sayıda meşgul Python iş parçacığı yoğun yüklü bir
bilgisayarı paylaştığında geçmişle birlikte artar. 100 MB tam yükteki bir hattın yaklaşık 30
dakikasını, %10 yükteki birinin yaklaşık beş saatini tutar: yoğun bir hatta daha fazlasını
verin (Geçmiş sekmesinden).

**Geçmişten oynatma** (operatörler, bir kaydı oynatmadaki gibi): hattın geçmişinin bir zaman
aralığı ya da tek bir oturumu, bir kayıt dosyasınınkiyle aynı oynatmayla (yukarıda) hatta
yeniden gönderilir: onu başlatan kişi olarak, hattın gönderim kuralları ve kilitleri üzerinden;
hat gönderemiyorsa reddedilir ve bu durum değişince biter; diğer oynatmalarla birlikte
listelenir (*Oynatma* sekmesi) ve orada duraklatılır, adım adım ilerletilir ve durdurulur.
*Oynatma* sekmesinde *Geçmişten oynat…* (ya da Geçmiş sekmesinde gösterilen olaylar için *Bu
aralığı yeniden oynat…* veya bir oturumda *Yeniden oynat…*): başlangıç ve bitiş (bitiş: şimdi
için boş) ya da bir oturum numarası; çerçeveler: hepsi, alınanlar (`CAN_RX`: diğer düğümler ve
bu bilgisayarın diğer programları) ya da ser2netweb oturumlarının gönderdikleri (`ok`); tek
başına bir oturum kendi çerçevelerini gönderir. Hız 0,01 ile 1000 arası, *olabildiğince hızlı*
(kayıttaki zamanlar yok sayılır: hattın hızında), turlar, kimlikler. *Önizleme* gidecekleri
sayar (çerçeveler, alınanlar ve gönderilenler, ne kadar süre, kimlikler). Hiç hatta ulaşmamış
çerçeveler (reddedilen, süresi dolan, başarısız olan), hata çerçeveleri ve bir boşluktaki
çerçeveler asla gönderilmez; bir uzak istek geçmişin tuttuğu DLC ile gider (geçmiş DLC tutmaya
başlamadan önce yazılmış bir geçmişten uzunluk 0 ile). Aralık oynatma başlayınca biter:
geçmişin de kaydettiği kendi çerçeveleri sonraki bir turda asla yeniden oynatılmaz. Çerçeveler
giderken geçmişten okunur (kartın çerçeve sayısı ilk tur bitene kadar bir üst tahmindir;
*Durdur* onu hemen bitirir, büyük bir aralıkta da; birkaç turda, bir turun çerçeveleri 8 MB'a,
yaklaşık 320 000 klasik çerçeveye sığarsa sonraki turlar için tutulur, yoksa her tur geçmişi
yeniden okur). Bu sırada geçmiş aralığın bir bölümünü boyut sınırı yüzünden atarsa ya da
temizlenirse oynatma bir hatayla biter. Oynatma, geçmişin çerçevelerle birlikte tuttuğu monoton saat damgalarıyla
zamanlanır; böylece bilgisayar saatinin bir sıçraması (ileri, geri, pil destekli saati olmayan
bir bilgisayarın ilk zaman eşitlemesi) ne bir duraklama ne de bir patlama olur; `from` ve `to`
kaydedilen zamanlardır. Olabildiğince hızlı oynatmada turlar arası bekleme korunur ve kartın
gecikmesi, bir çerçevenin teslim edildikten ne kadar sonra hatta olduğudur. Oynatma hattın
geçmişinde (aralık ya da oturum ve kimin başlattığıyla replay-start / replay-end) ve denetim
kaydında (`can_history_replay`, `can_job_start`, `can_job_end`) yer alır.

**REST:** `POST /api/v1/can/buses/{id}/replays/history` ile `{"from": "2026-12-13T10:00:00Z",
"to": ..., "session": n, "direction": "all" | "rx" | "tx", "speed": 2, "asap": true, "loops":
1, "ids": "...", ...}` (`from` / `to`: RFC 3339 ya da sayı veya metin olarak 1970'ten bu yana
ns; `from` ya da `session` gerekir; operator token'ları) bir kaydın oynatması gibi yanıt
verir (`result.source`: `history`);
`GET .../replays/history/preview?from=&to=&session=&direction=&ids=&exclude=` (operator
token'ları). Geçmişin kendisi (oturumlar, olaylar, indirmeler, zincir denetimi)
`/api/v1/history/c-<bus id>/...` altında okunur.

## REST API, akış protokolü, metrikler

- **REST:** bearer token ile `/api/v1/can/...`; gövdeleri ve yanıtlarıyla tüm liste
  `GET /api/v1/openapi.json`'dadır (token gerekmez), bir özet de rehberin
  [*REST API*](kilavuz/rest-api.md) sayfasında. `GET /api/v1/info` `can`, `can-lend`, `can-record` ve `live-settings`
  özelliklerini listeler: bir hattın yanıtında `live_change` (`null`, `changed`, `added`), bir
  değişikliğin yanıtında `"saved": false` vardır; `GET .../buses/{id}/default` `config.json`'un
  tuttuğudur, `POST .../save-default` ve `.../revert` (admin token'ı; canlı silinmiş bir hat
  için de) hattın canlı değişikliğini korur ya da bırakır, `GET /api/v1/live-changes` her canlı
  değişikliği listeler. JSON'da çerçeveler:
  `{"id": "123" | "18DAF110x", "data": "0102", "fd": false, "brs": false, "rtr": false, "len": n, ...}`
  (29 bitlik bir kimlik `x` ile biter); alınan bir çerçevenin `"dlc"`'si de vardır (klasik bir
  çerçevenin, taşıdığı yerde 9 ile 15 arası değeri) ve gönderilecek bir çerçevede, cc-len8-dlc
  çalıştıran bir hatta 8 veri baytıyla `"dlc": 9..15` olabilir. `PUT .../buses/{id}/settings`
  hattın `bus` bölümünün `manage` dışındaki her alanını alır (verilmeyenler istendiği gibi
  kalır, sürücü testleri için modlar ve TDC de) ve adaptörün çalıştırdığıyla yanıt verir,
  yapamadığında `ok: false` ve nedeniyle; ayarladığı, hattın canlı bir değişikliğidir.
  `POST .../buses/{id}/send` her çerçevenin sonucunu yankısı gelince verir, varsayılan olarak
  bir saniye bekler (`?wait=` ile 0–30 s); gönderim yanıttan sonra da sürer: yanıttaki
  `batch`, her çerçevenin son sonucunu (gönderildi, süresi doldu, nedeniyle başarısız, bir ret)
  bildiren `GET .../send/{batch}` ve henüz kuyrukta bekleyen çerçevelerini bırakan
  `DELETE .../send/{batch}` içindir (adaptöre geçmiş olanlar geri alınamaz). Bekleme olay
  döngüsünde (event loop) yürür ve iş parçacığı (thread) tutmaz; hat durursa gönderim biter ve
  o anda son sonucu belli olmayan bir çerçeve — hâlâ kuyrukta bekleyen ya da adaptöre geçmiş
  (yine de gitmiş olabilecek) bir çerçeve — `failed` (`session-closed`) olur.
- **Canlı akış:** `/api/v1/can/buses/{id}/stream` adresinde bir WebSocket, alt protokol
  `ser2netweb.can.v1`, bir bearer token ya da web arayüzünün oturumuyla: iki zaman
  damgasıyla ikili çerçeve grupları, olaylar (sonuçlar, kayıplar, durum, ayarlar, kilitler),
  denetim istekleri (süzgeçler, periyodik çerçeveler, kilitler, ayarlar, boşaltma, yeniden
  başlatma), bir yeniden bağlanmadan sonra bir sıra numarasından devam etme (hattın son
  çerçevesinin ötesindeki, hat yeniden başlamadan önceki döneme ait bir numara, sunucunun
  tuttuğu çerçeveleri ve `reset: true` alır). `subscribe` ile kendine bir ad veren (`client`)
  bir istemci, sunucunun hâlâ açık sanabileceği önceki bağlantısını böylece bitirir. Mesajlar `ser2netweb/can/stream.py` içinde
  tanımlıdır (istemci paketinde bayt bayt aynı bir kopyası var). Kullanıcı ve hat başına en
  fazla 4, hat başına 16, toplamda 64 akış.
- **Metrikler** (`/metrics`, yalnızca CAN hatları varken): `ser2net_can_buses`,
  `ser2net_can_bus_state` ve `ser2net_can_link_state` (durum başına bir seri),
  `ser2net_can_frames_rx_total`, `ser2net_can_frames_tx_total`,
  `ser2net_can_error_frames_total`, `ser2net_can_frames_dropped_total` (ser2netweb'in
  altında kaybolanlar: soket tamponu, adaptör), `ser2net_can_bus_load_percent`,
  `ser2net_can_tec`, `ser2net_can_rec`, `ser2net_can_sessions`; etiketler `bus` ve `id`.
  Sayaçlar bir hat başlayınca sıfırdan başlar. `/api/v1/health`, systemd durum satırı ve
  LAN kümesinin filo görünümü çalışan hatları sayar.
- **HTTP üzerinden canlı pcapng:** `GET /api/v1/can/buses/{id}/pcap` (her token; sayfanın
  oturumu da) hattın çerçevelerini o andan itibaren, hat durana ya da istemci gidene kadar,
  yerleşik akışın sınırlarıyla pcapng olarak akıtır; `POST .../identify` (operatörler)
  adaptörün LED'ini yakıp söndürür.
- **Dosyalar:** veri dizininde `can/<bus id>/` (veritabanları; `replay/`: çalışan bir
  oynatma için yüklenen kayıt dosyaları), `logs/can/<bus id>.log`, `traces/can/`
  (kayıtları); yedekler ve bir yöneticinin eşleme dışa aktarımı hatları da taşır (`can_buses`). Bir 3.1
  sürümü ilk kaydedişinde `can_buses`'ı `config.json`'dan atar (en yeni yedek onları
  tutar).

## Sorun giderme

### Yalnız bir hedef onay almıyor

*Belirti:* hedef aynı çerçeveyi tekrar tekrar gönderir, hata çerçeveleri var, geçerli çerçeve
yok; siz gönderdiğinizde çerçeveniz gönderme yolunda **takılı** kalır ve adaptörün gönderme
sayacı 128'de durur (hata pasif, asla bus-off değil). *Teşhis:* "Hata çerçeveleri var ama
tek bir geçerli çerçeve yok" (adaptör sadece dinliyor) ya da "Bu adaptörün çerçevelerini
kimse onaylamıyor". *Çözüm:* hatta katılan ikinci bir düğüm (**Hatta katıl** ile adaptörün
kendisi), aynı bit hızı ve normal modda, beslemesi olan bir alıcı-verici. "Yalnızca
analizör takılıyken çalışıyor", aynı şeyin hedefin tarafından görünüşüdür: Teşhis sekmesi
bunu not eder ("Bu adaptör her çerçeveyi onaylıyor"). **Boşalt**, artık gitmemesi gereken
bir çerçeveyi atar.

### Sonlandırma ve kablolama

*Belirti:* geçerli çerçeveler arasında hat hataları, hata çerçeveleri, hata pasif, gelip
giden bir düğüm. CAN, iki ucunun her birinde 120 Ω ister: güç kapalıyken CAN-H ile CAN-L
arasında yaklaşık 60 Ω. Leaf v3'ün kendi sonlandırıcısı yoktur. CAN-H'nin CAN-H'ye,
CAN-L'nin CAN-L'ye gittiğini ve ortak bir toprak olduğunu kontrol edin.

### Yanlış bit hızı

*Belirti:* her çerçeve bir hatayla biter, alma sayacı 128'e tırmanır, göndermeyi sürdüren bir
düğüm bus-off olur. *Teşhis:* "Düğümler büyük olasılıkla farklı bit hızlarında çalışıyor"
(ya da sadece dinlerken "Hata çerçeveleri var ama tek bir geçerli çerçeve yok"). *Çözüm:*
**bit hızı taraması** (Bit zamanlaması sekmesi) diğerlerinin kullandığı hızı bulur;
hesaplayıcı hedefin gerçek saati için yazmaçları hesaplar (16 MHz sanılan 8 MHz'lik bir
kristal bit hızını yarıya indirir). CAN FD: veri hızı, bit hızı geçişi ve ISO modu da aynı
olmalıdır; "CAN FD çerçeveleri geçmiyor" ve "Bu adaptör CAN FD çerçevelerini bozuyor
olabilir", FD hattındaki klasik bir düğümü işaret eder.

### Bus-off

*Belirti:* başlıktaki *Hattaki durum* **bus-off** der, bir uyarı, "Adaptör bus-off durumunda"
bulgusu (döngü için "Adaptör tekrar tekrar bus-off oluyor"), *bus_off* alarm kuralı,
`ser2net_can_link_state{state="bus-off"}`. Adaptör yeniden başlayana kadar hiçbir şey
göndermez: yeniden başlama süresinden sonra kendiliğinden (varsayılan 100 ms; 0 yalnızca elle
demektir) ya da **Bus-off sonrası yeniden başlat** ile (Gönder sekmesi, `POST .../busrestart`,
istemci kütüphanesinin `busrestart()`'ı). Linux'ta yeniden başlatma yardımcıyı ister. Tekrar
tekrar bus-off, yeniden başlatmanın yalnızca tekrarladığı gerçek bir arıza (bit hızı,
kablolama) demektir.

### "No buffer space available"

Bir SocketCAN programı bunu arayüzün gönderme kuyruğu dolduğunda alır; neredeyse her zaman
kimse onaylamadığı ve ilk çerçeve sonsuza kadar yeniden denendiği için. ser2netweb
adaptörün kuyruğunu asla doldurmaz (4 çerçevelik bir pencere; tek başına gönderen bir
istemci için en fazla arayüzün `txqueuelen` değeri ve yalnızca onaylayan bir hatta):
çerçeveler her istemcinin
kendi kuyruğunda bekler, yol **takılı** olarak gösterilir, en uzun bekleme süresinden fazla
bekleyen bir çerçeve `expired` olur ve kuyruğu dolu bir istemci `queue-full` alır. Onaylamayı
düzeltin (yukarıda); `attach`'ın yerel bir vcan'inde köprünün retleri sayılır ve günlüğe
yazılır.

### Kayıp çerçeveler

Başlıktaki **Kayıp** ve `ser2net_can_frames_dropped_total` ser2netweb'in altında kaybolan
çerçeveleri sayar (soketin alma tamponu, adaptörün taşması); İstemciler sekmesi bir
istemcinin alamadığını sayar ve istemciler `lost` olayları alır. *Teşhis:* "Adaptör çerçeve
kaybetti", "Adaptör ile ser2netweb arasında çerçeveler kayboldu" (yardımcıyı başlatın: alma
tamponunu büyütür), "Bir istemci yetişemedi".

### Leaf v3 tanınmıyor

*Belirti:* hat adaptörün orada olmadığını söyler ("Adaptörü tak …"), `ip link`'te `can0`
yoktur, `lsusb` `0bfd:0117` gösterir. *Sağlık raporu:* çekirdeğin sürümüyle "Linux X,
Kvaser Leaf v3 cihazını tanımıyor" ya da `kvaser_usb` eksikse "… için sürücü yok" (Ubuntu:
`linux-modules-extra-$(uname -r)`). *Çözüm:* Linux 6.9 ya da sonrası (Ubuntu 24.04: HWE
çekirdeği) ya da elinizdeki çekirdek için Kvaser'in kendi sürücüleri.

### Kvaser'in linuxcan'i kurulu

*Sağlık raporu:* "kvaser_usb sürücüsü kara listede" (modprobe dosyası ve satırıyla) ve
"Kvaser'in linuxcan sürücüleri yüklü". linuxcan (Linux için CANlib) çekirdeğin sürücüsünü
kara listeye alır, bu yüzden Kvaser adaptörlerinin `can0`'ı olmaz. Ya kara liste satırını ve
linuxcan'i kaldırıp adaptörü çıkarıp yeniden takın (SocketCAN) ya da linuxcan'i tutun ve
hattın arka ucunu `pythoncan`, arayüzünü `kvaser` yapın.

### Windows: Kvaser kanalı başka bir programda

*Belirti:* istenenle ve adaptörün çalıştırdığıyla birlikte "Adaptör istenenden farklı
ayarlarla çalışıyor"; *Teşhis:* kanalın init access'ini başka bir programın tuttuğunu
söyleyen "Adaptör istenen ayarlarla çalışmıyor". CANlib bit hızını ve modları kanalı ilk
açan programa verir ve diğerlerini sessizce yok sayar. O programı kapatın (CanKing, başka
bir CANlib aracı) ya da orada aynı bit hızını ayarlayın; diğer program kanalı bıraktıktan
sonra yaklaşık 5 sn içinde hat kanalı kendi ayarlarıyla kendiliğinden kurar. Ya da önce
ser2netweb'i başlatın. Bu arada yapılan bir ayar değişikliği bu nedenle reddedilir. Onay
verecek bir kanalda (ve kanal başka bir programda değilken) sadece dinlemesi gereken bir
hat, hatta katılmak yerine yeniden kapatılır.

### Linux'ta ayarlar uygulanmadı

*Belirti:* aynı uyarı, "ser2netweb yardımcısı (helper) gerekir (ya da ser2netweb'in
CAP_NET_ADMIN ile çalışması)" ile; *sağlık raporu:* "ser2netweb CAN arayüzlerini kendi
başına değiştiremiyor". Yardımcıyı başlatın ve arayüze `/etc/ser2netweb/helper.json` içinde
izin verin ya da arayüzü systemd-networkd / `ip link` ile kurup **Adaptörün bit
zamanlamasını ve modlarını ayarla** işaretini kaldırın. networkd ile hattın formu
networkd'nin ayarladığını istemelidir.

### CAN soketleri açılamıyor

*Sağlık raporu:* "CAN soketleri açılamıyor". `can_raw`'ı yükleyin (`sudo modprobe can_raw`)
ve elle kopyaladığınız bir birimin `RestrictAddressFamilies=` içinde `AF_CAN`'i listelediğini
kontrol edin.

### WSL2

WSL2, Windows bilgisayarın bir USB adaptörünü ancak usbipd-win ile bağlandıktan sonra görür
ve WSL çekirdeğinde CAN modülleri ve sürücüler olmayabilir (`sudo modprobe vcan` ve sağlık
raporu söyler). Windows bir geliştirici PC'sinde en basiti istemciyi Windows'un kendisinde
çalıştırmaktır (Kvaser sanal kanalı, python-can); WSL2 içinde `dump`, `send`, `pcap` ve
python-can arayüzü yalnızca ağı ister, `attach --vcan` ise WSL çekirdeğinde `vcan` ister.
Bunların hiçbiri henüz WSL2'de denenmedi.

## Kvaser Leaf v3 uygulamada

İki Leaf v3'ün (firmware 3.38) Ubuntu 24.04'te Linux 7.0 (`kvaser_usb`) ile ve Windows 10'da
Kvaser'in 5.53 sürücüleri (CANlib) ve CanKing 7.6 ile gösterdikleri:

- **Hata sayaçları.** Leaf, gönderme ve alma hata sayaçlarını hata pasifken bile 0 / 0
  olarak bildirir; `kvaser_usb` üzerinden de CANlib üzerinden de (`ip -details` hiç
  `berr-counter` satırı göstermez). ser2netweb onları 0 olarak değil, bilinmiyor olarak
  gösterir ("TEC – · REC –") ve teşhis onlarsız çalışır. Durum (hata etkin, pasif, bus-off)
  doğrudur.
- **Hata çerçeveleri.** Linux onları hat hatası sınıfıyla ve protokol ayrıntısı olmadan
  verir ("onay yok" bayrağı yok): kimsenin onaylamadığı bir çerçeve 16 hat hatası, sonra hata
  pasif olarak görünür. Hat hatası bildirimi kapalıyken hiç hata çerçevesi yoktur, hata
  pasife geçiş için bile; durum, hattın durum bilgisinde (status) yer alır. Hata uyarısı
  adımı yoktur: bildirilmeyen sayaçlarla durum, etkinden doğrudan pasife geçer.
  `kvaser_usb` hata pasife girişi bildirir ama çıkışı bildirmez: ser2netweb, son hata
  çerçevesinden bu yana kendi çerçevelerinden 128'i onaylanıp bir çerçeve de alınınca hattı
  yeniden hata etkin sayar, çünkü sayaçlar o zamana kadar düşmüş olmalıdır (sürücünün
  bildirdiği durum, status'ta `reported_state` olarak kalır).
- **Modlar.** Klasik CAN 10 kbit/s – 1 Mbit/s, CAN FD 1 Mbit/s / 8 Mbit/s'e kadar, sadece
  dinleme ve `cc-len8-dlc`. `kvaser_usb`'de tek deneme, üçlü örnekleme, presume-ack ya da
  loopback modu yoktur (bu nedenle reddedilir); python-can'de de tek deneme modu yoktur.
  CANlib üzerinden ser2netweb non-ISO CAN FD'yi ve cc-len8-dlc'yi ayarlar ve TDC'yi
  adaptöre bırakır (bkz. [Windows](#windows-python-can-üzerinden-kvaser-canlib)); CANlib'in
  hazır bit hızları üç örnek bildirse de Leaf v3 bir bit hızının kuantumlarıyla üçlü
  örneklemeyi kabul etmez (bu nedenle reddedilir); loopback ve presume-ack de orada reddedilir
  ve loopback ile kaydedilmiş bir hat hiçbir şey göndermez. Linux onun için hiçbir verici
  gecikme dengelemesi değeri bildirmez (bu yüzden TDC gridir).
- **CAN FD zamanlaması.** Bit hızı nominal örnekleme noktasında geçiş yapar, bu yüzden CAN
  FD düğümleri tahkim evresini aynı noktada örneklemelidir. CANlib'in hazır ayarları Linux'un
  yaptığını yapmaz (500 kbit/s'te %87,5 yerine %80, 8 Mbit/s'te %70 yerine %60) ve
  Windows'taki bir Leaf ile Linux'taki bir Leaf bunlarla 500k/2M, 500k/4M, 500k/8M ve 1M/8M
  çerçevelerini kaybetti. Bu yüzden örnekleme noktaları adaptöre bırakıldığında ser2netweb
  CANlib üzerinden bir Kvaser'i Linux'un `kvaser_usb`'sinin ona verdiği zamanlamayla (aynı
  kuantumlar) çalıştırır, böylece iki düğüm anlaşır; verilen örnekleme noktaları ikisinde de
  olduğu gibi kullanılır.
- **CANlib üzerinden gönderme hızı.** Her çerçeve yankısı geri gelene kadar pencerede
  (`tx.window`, 4) bekler. Windows'ta CANlib üzerinden bir hat, bit hızı ne olursa olsun
  saniyede yaklaşık 450 çerçeve gönderdi (8'lik bir pencereyle yaklaşık 900); Linux'ta aynı
  Leaf 1 Mbit/s'te saniyede 3300 çerçeve gönderdi. İkisi de 3.12.0'dan önce ölçüldü.
  Windows'taki değerin büyük kısmı ser2netweb'in kendi beklemesiydi: 3.12.0'a kadar (dahil)
  Windows'ta gönderme iş parçacığı, bekleyen çerçeve varken bir yankıyı 10 ms'ye kadar geç
  fark ediyordu. Artık yaklaşık bir milisaniye içinde devam eder ve tek başına gönderen bir
  istemcinin en fazla 8 ms'lik, en fazla 32 çerçevesi yankılarını birlikte bekler (grup,
  `tx.burst_ms`; SocketCAN'de en fazla arayüzün `txqueuelen` değeri kadar). Bir Leaf'in
  CANlib üzerinden şimdi ulaştığı hız henüz ölçülmedi: hattın sınırına yakın bir yük testi
  için yükü Linux'tan üretin. Rest-bus zamanlaması ve saniyede 100 çerçevelik bir
  dayanıklılık testi (soak) eski hızın da çok altındaydı.
- **Windows'ta bus-off.** Leaf CANlib üzerinden bus-off'tan kendiliğinden çıkar. Yeniden
  başlama süresi 0 iken ser2netweb bus-off anında tutamaçlarını hattan çeker (off bus),
  böylece hat, Linux'taki gibi, elle yeniden başlatılana kadar bus-off kalır. Bu, başka bir
  program (CanKing) kanalı hatta tutup kanal yeniden hata etkin bildirdiğinde de geçerlidir.
  Bir yeniden başlama süresiyle Leaf çoğu zaman bu süre dolmadan geri gelir. Her bus-off
  günlükte yer alır (bir döngüde 10 sn'de bir satır, sayısıyla).
- **Bir hattaki hata çerçeveleri ve durumlar.** `kvaser_usb` hata çerçevelerini ayrıntısız
  "bus error" olarak (bit, stuff, form ya da onay sınıfı yok), CANlib ise "protocol error"
  olarak verir; bir durum değişikliğinde art arda gelirler. Bir Leaf sadece dinlerken, başka
  eşi olmayan bir düğüm çerçevesini arka arkaya tekrarlar ve her kopya geçerli bir çerçeve
  olarak gelir (hata pasif olan gönderici hata bayraklarıyla kimseyi rahatsız etmez); teşhis
  bunu adlandırır. Bit hızı taraması da böyle bir göndericiyi bulur.
- **Gönderme yolu.** Arayüz "No buffer space available" demeden önce yaklaşık 138 çerçeve
  alır (10'luk kuyruğu artı adaptörünki); Boşalt arayüzü kapatıp açar, bu da bekleyeni atar.
  Sürücü arayüzün her başlatılmasını kendi yeniden başlatma sayacında sayar, bu yüzden
  status'taki "restarts" kurulumları ve boşaltmaları da sayar; bus-off'lar ayrı sayılır.
- **Zaman damgaları.** Linux 7.0 alınan ve gönderilen çerçeveleri adaptörün saatiyle
  damgalar.
- **LED.** "LED'ini yakıp söndür" Linux'ta (`ethtool --identify`, Linux 6.17'den itibaren) ve Windows'ta çalışır;
  Windows'ta LED'leri sırayla yakıp söndürür (kanal hattayken tek bir uzun "açık" hiçbir şey
  göstermez).
- **Sonradan takılan, yeniden numaralanan.** CANlib, ser2netweb başladıktan sonra takılan
  (ya da USB/IP üzerinden bağlanan) bir adaptörü bulur ve sonra kanallarını yeniden
  numaralar: gelen bir Leaf bir sanal kanalın numarasını alabilir. Hatlar cihazlarını korur
  (Kvaser adaptörleri seri numarasıyla; sanal kanallar `0:0`, `0:1` olarak, yani sanal
  cihazdaki kanallarıyla).
- **Seri numarası** Linux'ta ve Aygıt Yöneticisi'nde `014244-27449` (EAN'ın sonu, sonra seri),
  CANlib'de `27449`'dur; ser2netweb CANlib üzerinden ikisini de, Linux'ta (SocketCAN ve
  adaptörü ödünç vermek) uzun olanı kabul eder.
- **Ödünç verme.** usbip-win2 0.9.8.1 (imzalı, yeniden başlatma gerektirmez, bağlamak için
  yönetici gerekmez) ödünç alınmış bir Leaf'te CanKing'i yereldeki gibi çalıştırır;
  Windows'tan "LED'ini yakıp söndür" sunucudaki Leaf'i yakıp söndürür. Ağda kısa bir kesinti
  (onlarca saniye) ödüncün yeniden bağlanma süresi içinde kendiliğinden düzelir, uzun bir
  kesinti ödüncü bitirir; ondan sonra usbip-win2 `usbip.exe attach … --stop` yapılana kadar
  eski bus id'yi denemeyi sürdürür.

## Donanımda henüz denenmeyenler

Donanımda denenenler (bkz. yukarı): bilgisayar başına bir Leaf v3 ile ve hat olmadan, Linux ve
Windows arka uçları, yalnız bir adaptörün teşhisi, ayarlar, CAN FD kurulumu, LED, çıkarıp
yeniden takma, aynı kanalda CanKing ve ağ üzerinden geliştirici istemcileri. Sonra tek bir
hatta iki Leaf v3, biri Linux'ta (`kvaser_usb`) biri Windows'ta (CANlib); önce 250 kbit/s'te
kısa, sonlandırmasız bir kabloda (iki yönde trafik ve sırası, adaptörün zaman damgaları,
gecikme, bus-off döngüleriyle bit hızı uyuşmazlıkları, kendiliğinden ve elle yeniden
başlamalar, sadece dinleme ve Boşalt, bit hızı taraması, %1 içinde rest-bus simülasyonu
çevrim süreleri, %60 yük, kayıtlar ve oynatma, CanKing köprüsü, geliştirici istemcileri,
diğer düğüm gönderirken Windows'a ödünç verme), sonra iki ucundan 120 Ω ile sonlandırılmış
olarak: %70 ile %87,5 arası örnekleme noktaları, 1 ve 2 atlama genişlikleri ve yazmaç tarzı
segmentlerle 10 kbit/s'ten 1 Mbit/s'e her klasik bit hızı, farklı noktalarda örnekleyen iki
düğüm; CAN FD 250k/1M, 250k/2M, 500k/1M ile 500k/8M arası ve 1M/2M ile 1M/8M arası, 64 bayta
kadar her uzunluk, bit hızı geçişiyle ve geçişsiz, veri örnekleme noktaları verilmiş ve açık
bırakılmış; ikisinde de non-ISO CAN FD ve non-ISO bir düğüme karşı bir ISO düğüm (olması
gerektiği gibi başarısız); iki yönde klasik DLC 9 ile 15 arası; 1M/8M'de TDC auto; her
adaptörde olmayan modların nedeniyle reddedilmesi (loopback, presume-ack, üçlü örnekleme,
Linux'ta TDC, CANlib üzerinden manual TDC); 125k, 500k, 1M, 500k/2M ve 1M/8M'de aynı anda iki
yön, tek bir çerçeve kaybolmadan ya da sırası bozulmadan; adaptörün saatiyle gecikme
(1 Mbit/s'te 0,4 ms, 1M/8M'de 0,5 ms, 125k'de 1,3 ms); ve her yönde saniyede 100 çerçeveyle
bir gece boyu çalıştırma (son kodla 8,7 saat), kayıpsız.

Henüz denenecekler: 1 Mbit/s'te tam yük (saniyede yaklaşık 8000 çerçeve; test tezgâhı
Linux'tan 3300'e, Windows'ta CANlib üzerinden yaklaşık 450'ye ulaştı, ikisi de 3.12.0'ın tek
gönderen için grup gönderiminden önce), bit başına üç örnek
alan bir Leaf v3 (125 kbit/s'te reddetti), CANlib üzerinden yüksek bir örnekleme noktasında
4'lük bir atlama genişliği (reddedildi: CANlib'in klasik parametreleri böyle bir zamanlamaya
izin vermiyor) ve özel modda yalnızca fiziksel kanal açan üretici araçları, J2534 ve RP1210.
Özel mod deneysel kalır.
