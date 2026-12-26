---
title: "Özellikler: seri port, ağ, web arayüzü, güvenlik"
description: "ser2netweb neler yapar: TCP, UDP ve seri↔seri köprüler, raw, telnet, RFC 2217 ve TLS, web arayüzü, bildirimler, hesaplar, REST API, yapay zekâ asistanları, CAN."
---

**🌐 [Türkçe](features.md) · [English](../../user-guide/features.md)**

# Özellikler

ser2netweb'in yaptıkları, alan alan: köprüler ve protokolleri, web arayüzü, izleme, bildirimler, hesaplar, REST API, yapay zekâ asistanları ve LAN cluster, CAN ve platformlar. Modbus ağ geçidinin ve MQTT'nin [kendi sayfası](modbus-mqtt.md) var.

## Seri port ve ağ

- **Taşıma modları:** TCP **sunucu** (dinleme), TCP **istemci** (dışarı bağlanma),
  **UDP**, ve **serial↔serial** köprüleme. TCP köprüleri için isteğe bağlı **TLS**
  (istemci sertifikaları, CA dosyası ya da parmak iziyle sunucu denetimi: bkz. [Güvenlik](security.md)). UDP,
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
  [`docs/tr/VIRTUAL-COM.md`](../VIRTUAL-COM.md)). 1 KiB'tan uzun bir telnet ya da RFC 2217
  alt müzakeresi (gerçekleri birkaç bayttır) o istemcinin oturumunu sonlandırır; nedeni
  log'a yazılır. **Seri BREAK:** telnet istemcisinin BREAK'i (IAC BRK: PuTTY'de *Special
  Command → Break*, telnet'te `send brk`) ve RFC 2217 istemcisininki (SET-CONTROL BREAK
  on/off ya da IAC BRK), kendilerinden önce gönderilen veriden sonra seri hatta ulaşır
  (telnet BREAK'i, eşleme başka bir süre vermiyorsa 0,25 sn sürer); salt okunur eşleme BREAK göndermez, bir RFC 2217
  istemcisinin açık bırakıp ayrıldığı BREAK de kapatılır. Aralarında veri olmadan bir
  kerede gönderilen BREAK'ler tek sayılır ve bir seferde en çok birkaçı uygulanır. Raw
  TCP'de bant içi BREAK yoktur. Komutlar veriyle sıralarını korur: istemcinin bir RFC 2217 ayar
  değişikliğinden önce gönderdiği veri eski ayarla çıkar. RFC 2217 istemcisi ayrıca
  SIGNATURE'a (`ser2net` ya da eşlemenin **RFC 2217 imzası**), BREAK / DTR / RTS ve gelen
  yön akış kontrolü sorgularına ve hat/modem durumu maskelerine yanıt alır; akış kontrolü
  aynı anda tek moddadır. Desteklenmeyen bir telnet seçeneği her istendiğinde reddedilir.
- **Client-side sanal COM:** uzaktaki portu yerel `COMx`/`tty` olarak göstermek için
  reçeteler (pyserial `rfc2217://`; Linux'ta rfc2217 eşlemesi için ttynvt, raw eşleme için
  `socat`; Windows'ta com0com + hub4com'un `com2tcp-rfc2217.bat`'ı, HW VSP3) — bkz.
  [`docs/tr/VIRTUAL-COM.md`](../VIRTUAL-COM.md).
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
- **Cihazı USB kimliğiyle bulma:** eşleme formundaki kutu (**Seri hat**) işaretlenince adaptör VID:PID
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
  istemci IP'leri (doluyken eski istemciyi atar), max bağlantı (varsayılan 1),
  eski-kullanıcıyı-at (yeni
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
    varsayılan 2) kadar sonra ve cihaz onun gönderdiklerini alınca kapatır; arada başka bir
    program cihazı kullanabilir. Açılış dizgesi o zaman her açılışta gönderilir, RTS / DTR
    de her seferinde ayarlanır. Web konsolu istemci sayılır; hex görünümü, MQTT ve sorgu
    dizesi portu açmaz.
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

## Web arayüzü

- **Onlarca eşleme:** tek ekrandan ekle/düzenle/sil/başlat/durdur, canlı durum.
  Listenin üstündeki özet (3.10.0) çalışan, durdurulmuş ve sorunlu eşlemeleri, alarmı
  olanları (veri yok alarmı, yanıt vermeyen Modbus unit'leri, kopuk MQTT bağlantısı, yazılan
  güvenli değerler) ve bağlı istemcileri sayar: bir sayıya tıklamak yalnızca o eşlemeleri
  gösterir, ikinci tıklama hepsini; CAN hatları varsa onların sayısına (çalışan / tümü,
  etkin alarmlarıyla) tıklamak CAN sayfasını açar. Arama, durum filtresi (*Çalışıyor*,
  *Durduruldu*, *Sorunlu*, *İstemcisi bağlı olanlar*, *Alarmı olanlar*), sıralama ve seçili
  eşlemeleri toplu başlat/durdur/yeniden başlat (*Gösterilenlerin hepsini seç*; toplu
  işlem yalnızca filtrenin gösterdiği işaretli satırlara uygulanır ve önce sorar). Sütununa
  sığmayan bir seri port ya da adres baştan kısaltılır, böylece onları birbirinden ayıran
  sonu görünür kalır (`…-if00-port0`); üzerine gelince tamamı görünür.
  Arama büyük/küçük harfe ve aksanlara bakmaz, Türkçe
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
  ([Değişiklik geçmişi](change-history.md)).
- **Türkçe / İngilizce arayüz:** üst menüdeki **TR / EN** ile seçilir (tarayıcıda hatırlanır);
  seçilmemişse tarayıcının dili ya da admin'in **Ayarlar → Web arayüzü erişimi**'nde seçtiği
  varsayılan dil.
  Bildirimler varsayılan dille gider; log'lar, denetim kaydı ve REST API İngilizce kalır.

## Gözlemlenebilirlik ve trace

- **Prometheus, Grafana ve merkezi Syslog (RFC 5424):** içe aktarmaya hazır Grafana panosu
  (`packaging/monitoring/grafana-dashboard.json`), Prometheus uyarı kuralları ve tarama
  şablonu ile denetim kayıtları, uyarılar ve servis günlükleri için dahili RFC 5424 Syslog
  akışı (UDP / TCP / TLS 1.2+, **Ayarlar → Syslog (RFC 5424)**) — ayrıntılar için bkz.
  [İzleme & Syslog](../MONITORING.md).
- **Gözlemlenebilirlik:** per-mapping trafik trace (hex/timestamp, döner dosyalar,
  arayüzden indirilir), Prometheus `/metrics`, denetim kaydı ekranı, canlı log görüntüleyici,
  **tarayıcı-içi seri konsol** (xterm.js, WebSocket — trafiği izle veya cihaza yaz; cihazın
  [son çıktısıyla](console.md#önceki-çıktı) açılır) ve
  iki yönlü, zaman damgalı **canlı hex görünümü**. Panodaki **Gelen / Giden** sayaçları
  (`/api/v1/status`'ta `bytes_in` / `bytes_out`, `/metrics`'te
  `ser2net_mapping_bytes_in_total` / `ser2net_mapping_bytes_out_total`) seri cihazdan
  okunan ve cihaza yazılan baytlardır; cihazı kaç istemci paylaşırsa paylaşsın bir kez
  sayılır (serial↔serial: A → B / B → A). Ağdan gelip cihaza yazılamayan veri (port açık
  değilken, port cihaz onu almadan kapandığında, istemcinin oturumu daha önce bittiğinde ya
  da bir UDP datagram'ı kuyruğu dolu bulduğunda) atılmış sayılır
  (`bytes_dropped`, `ser2net_mapping_bytes_dropped_total`), panoda işaretlenir ve loglanır.
- **Trafik geçmişi** (3.6.0): her eşleme ve CAN hattı kimin ne zaman ve nereden bağlandığını,
  cihaza neyin gidip geri geldiğini ve hatta ne olduğunu, hat başına bir boyuta kadar,
  özet zinciriyle döngüsel bir depoda tutar; süzgeçli, canlı izlemeli ve Modbus çözen bir
  Geçmiş sekmesi; metin, CSV, JSON Lines, pcapng, CAN kayıt biçimleri ya da ham arşiv olarak
  indirme ([Trafik geçmişi](traffic-history.md)); bir âna ad veren
  [işaretler](traffic-history.md#işaretler) (3.13.0) ve ikisinin arasını indirme; geçmişin bir klasöre, SFTP, FTPS, SMB, WebDAV ya
  da S3 uyumlu depolamaya dosya dosya gönderilmesi ve şifrelenmiş yapılandırma yedekleri
  ([Arşiv hedefleri](archives.md)).
- **Konsol komutları ve diziler** (3.6.0): kayıtlı komutlar (ortak, eşlemeye özel, hesaba
  özel), bekleme, doğrulama, hız ayarı, yankı denetimi ve parametreler içeren adım adım
  diziler; sunucuda bir ya da birçok eşlemede, her birinin kendi değerleriyle (tablo ya da
  CSV) çalışır, çalışırken portu tek başına tutar, döküm tutar; XMODEM / YMODEM ile dosya
  gönderme; hepsi REST API'de de ([ayrıntı](console.md)).
- **Tek REST çağrısıyla soru ve yanıt** (3.13.0): cihaza baytlar gider, tam yanıtı döner; bir
  ayırıcı, uzunluk, desen ya da duraklama yanıtı bitirir ([REST API](rest-api.md)).
- **BREAK süresi, tekrarlama ve SysRq** (3.13.0): istenen sürede BREAK, cihaz açılırken her
  saniye bir BREAK ve Linux SysRq tuşları; konsoldan ve REST ile
  ([ayrıntı](console.md#break-ve-sysrq)).
- **DTR ve RTS elle** (3.13.0): konsoldan, REST ile ve dizilerde; eşleme başına, bir kartı
  sıfırlamak gibi adlandırılmış desenlerle
  ([ayrıntı](console.md#dtr-rts-ve-sıfırlama-desenleri)).

## Bildirimler

- **Bildirimler:** webhook (JSON, Slack, Microsoft Teams, Discord, Telegram) ve/veya e-posta
  (SMTP). Varsayılan olarak açık olanlar: cihaz koptuğunda/geri geldiğinde, eşleme
  başlamadığında, dışa bağlanan bir eşleme uzak sunucusunu kaybettiğinde/yeniden
  bulduğunda ve **kartın gücü kapalı olabilir** (bir sıfırlamanın gücü açma
  isteği başarısız oldu: [Önyükleyici ortamı](bootloader.md)). Ayarlar'da istenirse
  işaretlenenler: istemci bağlanıp düştüğünde, hatalı
  girişte, veri diski neredeyse dolduğunda (trace'lerin beklediği boş alanın altına inince;
  all.log her durumda uyarır), **cihazdan veri gelmemesi** (eşlemenin formundaki *Alarmlar*
  bölümünde *Veri yok alarmı*: port açık ama cihaz o kadar saniyedir hiçbir şey göndermedi ya da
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
  sertifika yeniden bildirilmez; yenilenen sertifika baştan başlar), ser2netweb çalışırken **sistem saatinin değiştirilmesi** (bkz. [*Saat
  senkronizasyonu*](service.md#saat-senkronizasyonu)) ve **güvenli değerlerin yazılması** (bir gateway noktalarına
  `safe_value` değerini yazdı: broker ya da Sparkplug primary host, `safe_after_s` süresince
  yoktu), **yeni bir ser2netweb sürümü** (her sürüm için bir kez), **ser2netweb güncellendi**
  (daha yeni bir sürümün ilk açılışı), **güncelleme başarısız** (bkz. [*Güncellemeler*](updates.md)),
  **trafik içeriği eşleşti** (bir eşlemenin içerik kuralları: cihazın gönderdiklerinde ya da
  ona gönderilenlerde bir metin, düzenli ifade ya da hex baytlar, kısa bir alıntıyla; bkz.
  [Trafik içeriği uyarıları](content-alerts.md)), **içerik kuralı kapatıldı**
  (düzenli ifadesi çok uzun sürdü), bir **CAN hattı alarmı** ve geçmesi
  ([CAN hatları](can.md)), bir hattın **trafik geçmişinin** kaydedilmemesi, boşluğu ya da
  bozuk zinciri ([Trafik geçmişi](traffic-history.md)) ve bir **arşiv hedefinin** başarısız
  olması ya da geride kalması ([Arşiv hedefleri](archives.md)).
  Ayarlar → *Bildirimler* olayları sekiz alanda listeler: *Seri hatlar*, *Ağ ve
  istemciler*, *LAN cluster*, *Güncellemeler*, *Trafik geçmişi ve arşiv*, *CAN hatları*,
  *Önyükleyici ve güç* ve *Sistem*. Her alanın, olaylarını işaretleyen ya da temizleyen
  bir **Tümü** kutusu vardır; bir olayın altındaki kısa satır onu açıklar, kişisel veri
  gönderiyorsa hangisini gönderdiğini de söyler.
  Tekrarlar bastırılır (tekrar aralığı içinde yeniden kaybolan ya da geri gelen bir cihaz veya
  uzak sunucu, durum hâlâ öyleyse aralık bitince gönderilir), dakikada en çok 20 mesaj gider,
  bunların 15'i istemciler ve hatalı girişler için (gönderilmeyenleri all.log yazar), test
  mesajı da gönderilebilir. Webhook ve e-posta aynı anda gönderilir: yanıt vermeyen biri
  diğerini bekletmez. Bu olaylar gönderilsin ya da gönderilmesin all.log'a yazılır.
  Genel URL ayarlıysa (Ayarlar → Reverse proxy) her mesaj onunla biter, JSON biçiminde de
  bir `url` alanı olur. İstemci olayları istemcinin IP adresini, hatalı giriş hesap adını
  (ya da `(unknown user)`) ve IP adresini gönderir; *Kişisel verileri gönderme* seçeneği
  adresleri yalnızca ağlarıyla (`10.0.5.x`, IPv6 /48) gönderir, hesap adlarını ve trafik
  alıntılarını hiç göndermez; e-posta her alıcıya ayrı da gönderilebilir. Mesajlar *Web arayüzü erişimi*
  altında seçilen varsayılan dilde yazılır (o ayar tarayıcının dili iken İngilizce). SMTP kullanıcı adı ve parolasında ya da webhook
  adresinde Türkçe (ASCII dışı) harfler olabilir: kimlik bilgileri UTF-8 olarak (SMTP AUTH
  PLAIN / LOGIN / CRAM-MD5), adres IDNA ve yüzde kodlamasıyla gönderilir. Webhook adresindeki
  kullanıcı adı ve parola (`https://kullanıcı:parola@sunucu/yol`) HTTP Basic kimlik
  doğrulamasıyla gönderilir.
  **Microsoft 365** (`smtp.office365.com`, `smtp-mail.outlook.com`): Microsoft kullanıcı
  adı ve parolayla girişi (Basic kimlik
  doğrulamalı SMTP AUTH) mevcut kuruluşlarda Ocak 2027 sonundan itibaren adım adım varsayılan
  olarak kapatıyor. Böyle bir sunucu ayarlıysa Ayarlar → *Bildirimler* ve başlangıç logu bunu
  söyler. 3.13.0'dan beri e-posta, bir uygulama kaydıyla Microsoft 365 üzerinden **parolasız**
  gönderilebilir ([Microsoft 365 ile bildirim e-postası](alert-mail.md)). Bunun dışında
  kuruluşun bir yöneticisi
  [en çok 50 posta kutusunu](https://techcommunity.microsoft.com/blog/exchange/reminder-smtp-auth-basic-authentication-will-be-disabled-by-default-soon/4583078)
  31 Mart 2027'ye kadar muaf tutabilir ya da kendi posta relay'inizi, başka
  bir posta sunucusunu veya bir webhook'u (örneğin Teams) kullanırsınız.

## Güvenlik ve hesaplar

- **Güvenlik:** parola (ilk erişimde belirlenir, scrypt), yerel hesap başına isteğe bağlı
  iki adımlı giriş (doğrulama uygulamasından TOTP kodu), CSRF, imzalı-çerez oturum,
  login oran sınırı, sıkı güvenlik başlıkları; oturumlar çıkışta, parola değişince, kullanıcı
  bazında ya da herkes için (Ayarlar) kapanır, unutulan parola `ser2netweb --set-password` ile
  sıfırlanır (bkz. [Güvenlik](security.md)).
  Güvenilir ağlar için giriş zorunluluğu **Ayarlar → Web arayüzü erişimi**'nden kapatılabilir
  (ziyaretçiler seçilen rolle parolasız kullanır; bkz. [Güvenlik](security.md)).
- **Çok-kullanıcı / RBAC:** `admin` / `operator` / `viewer` rolleri — viewer salt-okunurdur
  ve cihazların gönderdiklerini izler; operator eşlemeleri yönetir, cihazlara gönderilenleri
  de görür (hex görünümü, trace dosyaları: cihaz isteminde yazılan bir parola da buraya
  düşer); admin her şey + kullanıcı yönetimi. Tek-parola kurulumları otomatik olarak bir
  `admin` kullanıcısına geçer.
- **LDAP / Active Directory auth (opsiyonel):** kullanıcılar dizine bind ederek doğrulanır;
  LDAP grup üyeliği role eşlenir. Yerel hesaplarla birlikte çalışır; `ldap3` gerektirir.
  LDAPS / StartTLS'te sunucunun sertifikası denetlenir (sistemin CA'ları ya da kendi CA
  dosyanız). Active Directory ve OpenLDAP kurulumu: [`docs/tr/SSO.md`](../SSO.md).
- **OIDC tek-oturum (SSO, opsiyonel):** Keycloak/Entra ID/Google/Okta ile PKCE'li
  authorization-code akışı; id_token doğrulanır (imza/iss/aud/exp/nonce), claim→rol eşlenir;
  izin verilen alan adları ve zorunlu claim'ler (3.13.0) kimlerin girebileceğini sınırlar.
  `authlib` gerektirir. Keycloak, Entra ID ve Google ayarları, `all.log`'da nelere
  bakılacağı: [`docs/tr/SSO.md`](../SSO.md).

## REST API ve LAN cluster

- **REST API:** otomasyon için JSON API (`/api/v1`) — eşleme CRUD, başlat/durdur/yeniden,
  durum ve portlar; **bearer-token** kimlik doğrulama (rol seçilebilir — `viewer`
  salt-okunur); OpenAPI 3.0 (`/api/v1/openapi.json`). Token, Ayarlar'dan üretilir. Bir
  değişiklik varsayılan olarak kaydedilene kadar canlıdır (`/live-changes`,
  `.../save-default`, `.../revert`).
- **Yapay zekâ asistanları (MCP):** Model Context Protocol konuşan bir asistan `/mcp` adresinde,
  bir REST API token'ıyla hatları listeler, cihazların gönderdiklerini okur ve trafik geçmişinde
  arar; varsayılan olarak kapalıdır ([ayrıntılar](ai-assistants.md)). **Asistan token'ıyla**
  (3.14.0) kendisine seçilen hatlarda çalışır da: komut gönderir, kartı sıfırlar, kayıtlı dizileri
  çalıştırır, CAN çerçevesi gönderir. Her hak kapalıdır, açıktır ya da önce bir insana sorar;
  konsola yazan hattı devralır, tek tık bütün asistanları duraklatır ([laboratuvarda](ai-lab.md)).
- **LAN cluster (filo yönetimi):** aynı ağdaki düğümler birbirini **otomatik bulur**
  (imzalı UDP broadcast — mDNS yok) ve bir düğüm **tüm düğümlerin eşlemelerini tek
  tabloda** gösterir (panodaki **LAN cluster** paneli: katlanabilir, katlı olup olmadığını
  her tarayıcı hatırlar, katlı panel yenilenmez); her satır hangi bilgisayara ait olduğunu
  (ad + IP) ve her düğümün
  **sağlığını** (uptime · sürüm · çalışan/toplam) belirtir. Operatörler bu ekrandan
  başka bir host'un eşlemelerini **uzaktan başlat/durdur/yeniden başlat ve düzenle** edebilir
  (3.11.0: panodaki gibi satırda **Başlat** ya da **Durdur** ve **Geçmiş**, gerisi satırın
  **Diğer** menüsünde). Broadcast'in ulaşmadığı yönlendirilmiş/L3 ağlar için **manuel peer** (host:port)
  eklenebilir. Güven = her düğümde **aynı paylaşılan anahtar** (Türkçe harfler dahil her
  karakter olabilir; kullanılmadan önce Unicode NFKC ile normalleştirilir, başka bir sistemde
  yazılan ya da yapıştırılan aynı anahtar da eşleşir); varsayılan kapalı, Ayarlar → LAN
  cluster'dan açılır. Düğümler arasındaki istekler anahtarı taşımak yerine onunla
  **imzalanır** (anahtarın kendisini yalnızca 2.8.0 ya da daha eski sürümle çalışan düğümler
  alır; bkz. [LAN cluster](cluster.md)). Eşlere her zaman doğrudan bağlanılır, hiçbir zaman HTTP
  proxy üzerinden bağlanılmaz (`HTTP(S)_PROXY` / `ALL_PROXY` yalnızca webhook ve SSO için
  geçerlidir). Bir eşin canlı değişiklikleri (3.4.0 ve sonrası) etiketlerle, canlı sildikleri
  gri satırlarla, **Varsayılan olarak kaydet** ve **Varsayılana dön** düğmeleriyle görünür.

## CAN

- **CAN hatları:** ağa açılan USB-CAN adaptörleri (Linux'ta SocketCAN, Windows'ta Kvaser
  CANlib): canlı trace, kimlikler, gönderme politikası ve kilitlerle gönderme, teşhis, bit
  zamanlaması, sürücü testleri, DBC sinyalleri, rest-bus simülasyonu, alarmlar, MQTT,
  kayıtlar (tetikleyiciyle yakalama, kara kutu, sürekli iz kaydı), kayıt dosyalarını
  yeniden oynatma ve seri + CAN zaman çizelgesi;
  python-can arayüzü ve vcan / Kvaser köprüleriyle `ser2netweb-can` istemcisi (MIT);
  socketcand, SLCAN, cannelloni ve pcapng servisleri; adaptörü USB/IP ile ödünç verme.
  Bkz. [*CAN hatları*](can.md) ve [`docs/tr/CAN.md`](../CAN.md).

## Paketler ve platformlar

- **Dağıtım:** resmi **Docker** imajı + `docker-compose`; **systemd** birimi;
  Linux+Windows × Python 3.10–3.15 **CI** (GitHub Actions).
- **Tamamen offline:** gerekli bağımlılıklar wheel olarak birlikte gelir, internet gerekmez
  (isteğe bağlı olanlar için [*Offline kurulum*](install.md#offline-kurulum-internetsiz-makine)'a bakın; standalone binary hepsini içerir).

---

**Sonraki:** [Modbus ve MQTT](modbus-mqtt.md) · **İlgili:** [Kurulum & Çalıştırma](install.md) · [Kullanım](usage.md) · [Örnek: USB seri cihazı ağda paylaşma](../use-cases/share-serial-port.md)
