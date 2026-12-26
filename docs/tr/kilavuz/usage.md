---
title: "Kullanım: eşleme ekleme, başlatma, düzenleme"
description: "ser2netweb web arayüzünü kullanmak: eşleme eklemek, başlatmak, durdurmak, kopyalamak, düzenlemek; konsol, Geçmiş paneli, Ayarlar, /metrics, paylaşılan seri portlar."
---

**🌐 [Türkçe](usage.md) · [English](../../user-guide/usage.md)**

# Kullanım

Web arayüzüyle çalışmak: eşleme eklemek, başlatmak, durdurmak, kopyalamak ve düzenlemek, satırın düğmeleri, konsol, Geçmiş paneli, Ayarlar ve /metrics.

- **Eşleme ekle:** form temel ayarlarla başlar — ad, tür (Seri ↔ Ağ / Seri ↔ Seri),
  **Etkin**, seri port ve parametreleri ve ağ tarafı: mod (server/client/udp), protokol,
  bind/remote IP:port. Geri kalan her şey katlanmış bölümlerdedir — **Seri hat**,
  **İstemciler ve erişim** (erişim kuralları), **Dışa bağlanma**, **UDP**, **TLS**,
  **Bağlantılar**, **Veri işleme**, **Alarmlar**, **Trace ve konsol**, **MQTT yayınlama**,
  **Modbus register okuma → MQTT** ve admin'ler için **Önyükleyici**; her birinde içinde ne
  olduğunu söyleyen bir satır ve ayarlarından kaçının yeni bir eşlemeninkinden farklı
  olduğunu gösteren, *2 değişiklik* gibi bir etiket vardır. Uygulanmayan bir bölüm (TCP
  sunucu için UDP, raw bir eşleme için Modbus okuma) gösterilmez; tarayıcının geçersiz
  bulduğu bir alan kendi bölümünü açar. 1100 px ya da daha geniş bir ekranda formun
  yanındaki bir dizin her bölüme götürür, aynı sayılarla; 721 px'ten itibaren düğmeler
  (**Eşleme oluştur** / **Uygula**, varsayılan olarak da kaydeden düğme, **İptal**)
  pencerenin altında kalır.
- **Başlat/Durdur/Yeniden başlat/Kopyala/Sil:** her satırda (Başlat ya da Durdur satırda,
  diğerleri satırın **Diğer** menüsünde). Bağlı istemci varken
  Durdur ve Yeniden başlat önce sorar (istemcilerin bağlantısı kesilir; durdurulan eşleme
  durdurulmuş kalır); Sil, silme varsayılan olarak kaydedilince eşlemenin log ve trace
  dosyalarını da siler (bir eşlemenin her değişikliği o zamana kadar canlıdır:
  [Canlı ve varsayılan ayarlar](live-settings.md)). **Kopyala**,
  `<ad> (copy)` (`(copy 2)`, …) adlı kapalı bir kopya oluşturur: bir sonraki boş port
  (taşıma protokolü ve adresine göre, ser2netweb'in kendi portlarından biri değil; 65535'ten
  sonra aşağı doğru aranır), MQTT client ID'si yok, base topic `<topic>-copy` (`-copy-2`,
  …) ve yeni adından türeyen bir Sparkplug B edge düğüm ID'si; böylece seri portu
  değiştirilince orijinalin yanında çalışabilir. Eşlemesi başlamayan bir kaydetme, Başlat
  ya da Yeniden başlat nedenini tek bir bildirimde söyler (portunu başka bir program
  dinliyorsa ne yapılacağıyla, bir dinleyici yeniden denenirken de orada dinleyebilir
  olunca başlatılacağıyla).
- **Düzenle** (satırın **Diğer** menüsü): eşleme değişmeden önce açılmış bir düzenleme
  formu (başka bir kullanıcı ya da sekme, bir başlatma ya da durdurma, REST API)
  kaydedilmez: girdiğin değerler ve bir notla geri gelir; yeniden kaydetmek o
  değişikliklerin yerine bunları yazar. Eşlemesi bu arada silinmiş bir form yeni bir eşleme
  olarak geri gelir. **Uygula** eşlemeyi canlı değiştirir;
  **Uygula ve varsayılan olarak kaydet** onu bir sonraki başlatmanın çalıştıracağı varsayılan
  da yapar; eşlemenin canlı değişikliği varsa form varsayılandan farklarını ve
  **Varsayılana dön**'ü gösterir.
- **Satırın düğmeleri** (3.10.0): her rol için **Konsol** ve **Geçmiş**; operator ve
  admin'ler için ayrıca **Başlat** ya da **Durdur** ve **Diğer**: **Yeniden başlat**,
  **Önyükleyici** (önyükleyicisi olan bir eşlemede), **Düzenle**, **Kopyala**, **Varsayılan
  olarak kaydet** ile **Varsayılana dön** (canlı değişikliği olan bir eşlemede) ve ayrı
  duran **Sil**'i içeren bir menü. Klavyeden Enter, Boşluk ya da ↓ menüyü açar, ↑ ↓ Home End
  menüde gezinir, Escape kapatır. 3.9'a kadar menüdeki öğeler satırın düğmeleriydi.
  Eşlemenin günlüğü ve trace dosyaları **Geçmiş**'in sekmeleridir (3.8.0 öncesinde
  satırdaki **Log** ve **Trace** düğmeleriydi; **Konsol** da **İzle**'ydi). Önyükleyicisi
  olan bir eşleme, operator ve admin'lere adının altında türünü ve durumunu da gösterir:
  bkz. [Önyükleyici ortamı](bootloader.md).
- **Konsol:** tarayıcıda canlı seri terminal (xterm.js); salt okunur olmayan ağ
  eşlemelerinde operator'ler cihaza yazabilir (Modbus gateway konsolu yalnızca hattı izler
  ve hex görünümünde açılır); konsoldaki **BREAK gönder** düğmesi, telnet istemcisinin
  BREAK'i gibi seri hattı 0,25 sn break durumunda tutar (denetim kaydına `mapping_break`
  olarak yazılır; başka süreler, tekrarlama ve Linux SysRq: [BREAK ve
  SysRq](console.md#break-ve-sysrq)). Konsol, cihazın son çıktısıyla açılır (3.13.0; eşlemede başka bir değer
  seçilmedikçe 16 KB): bkz. [Önceki çıktı](console.md#önceki-çıktı). Operator'ün metin görünümü bir terminaldir: cihazın çıktısında bir terminal
  sorgusu (`ESC [ c`) varsa, tam ekran programların beklediği gibi, cihaza kendiliğinden yanıt
  verir; ikili protokol konuşan bir cihazı yalnızca izlemek için kendiliğinden bir şey
  göndermeyen hex görünümünü kullanın. Hex görünümü iki yönü gösterir; viewer'lar yalnızca cihazın
  gönderdiklerini görür. Eşleme durunca ya da yeniden başlayınca konsol bunu söyler ve
  kendiliğinden yeniden bağlanır; yetişemeyen bir tarayıcıya kaç bayt kaçırdığı söylenir.
  Türkçe (ya da başka) harfleri tek baytlı bir kod sayfasıyla gönderen bir cihaz için
  eşlemenin *Konsol metin kodlaması* ayarını seç (varsayılan UTF-8; ISO-8859-9,
  Windows-1254, CP857, ISO-8859-1, Windows-1252, CP437): konsol cihazın metnini bununla
  gösterir, yazılanı bununla gönderir; hex görünümünün metin sütunu da. Köprü baytları her
  durumda değiştirmeden iletir. Operator konsolunun yanındaki **Komutlar** paneli kayıtlı
  komutları ve dizileri tutar, onları sunucuda çalıştırır (birden çok eşlemede birden de)
  ve XMODEM / YMODEM ile dosya gönderir: bkz.
  [Konsol komutları ve diziler](console.md).
- **Geçmiş:** üç sekmeli bir panel. **Trafik geçmişi**: eşlemenin oturumları ve olayları,
  oldukları anda kaydedilir ([Geçmiş sekmesi](traffic-history.md#geçmiş-sekmesi)). **Günlük**: eşlemenin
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
- **Ayarlar** (geniş ekranda bölümlerin yanında, rolünün gördüğü bölümleri listeleyen ve
  okuduğun bölümü işaretleyen bir dizin durur; daha dar bir pencerede bu dizin en üstte,
  *Bu sayfada* altında katlıdır): *Parolanı değiştir*, **iki adımlı giriş**, **web arayüzü
  erişimi** (giriş zorunlu / parolasız rol), admin TLS (yol ver, dosyaları yükle veya self-signed üret; daha önce üretilen çift `*.bak`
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
  token'ıyla: `/api/v1/metrics`, bkz. [REST API](rest-api.md)): eşleme başına etkin olup olmadığı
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
  başarısız okumaları (`ser2net_modbus_unit_poll_errors_total`), yanıt vermeyen unit'ler için
  ara ayarlıysa her birine ara verilip verilmediği (`ser2net_modbus_unit_held_off`) ve o sırada
  yanıtlanan istekler (`ser2net_modbus_unit_held_requests_total`), bellekten yanıtlanan okumalar
  (`ser2net_modbus_from_memory_total`); çalışan her Modbus ağ geçidinin unit ve sonuca göre
  istekleri, yanıt zamanları ve hattın kullanımı
  ([Unit başına istatistikler](../MODBUS-MQTT.md#unit-başına-istatistikler)); MQTT'ye yayın yapan bir
  eşlemenin broker'ına bağlı olup olmadığı (`ser2net_mqtt_connected`) ve broker'a teslim
  edemediği mesajlar (`ser2net_mqtt_messages_dropped_total`); ayrıca `ser2net_up`, açılıştan beri görülen sistem saati atlamaları
  (`ser2net_clock_steps_total`), eşleme
  sayısı (`ser2net_mappings_total`), bir eşlemenin veri yok alarmında olup olmadığı
  (`ser2net_mapping_no_data`) ve event loop'un geciken kalp atışları
  (`ser2net_event_loop_stalls_total`, gecikmesi `ser2net_event_loop_lag_seconds`). Her
  serinin `# HELP` ve `# TYPE` satırı vardır. Oturum olmadan gelen bir scraper `401` alır (tarayıcı giriş
  sayfasına yönlenir) ve başarılı scrape'ler `all.log`'a yazılmaz.

## Başka programlarla paylaşılan seri portlar (Linux)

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
  [Gereklilikler](install.md#gereklilikler)); **meşgul port:** portu bu ser2netweb'in hangi eşlemesinin açık tuttuğunu ya da
  başka bir programın ne tür bir kilit tuttuğunu söyler.

**Linux seri port sorun giderme** ([`docs/tr/LINUX-SERIAL.md`](../LINUX-SERIAL.md)):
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

---

**Sonraki:** [Canlı ve varsayılan ayarlar](live-settings.md) · **İlgili:** [Konsol komutları ve diziler](console.md) · [Güvenlik](security.md) · [Linux'ta seri portlar](../LINUX-SERIAL.md) · [Örnek: USB seri cihazı ağda paylaşma](../use-cases/share-serial-port.md)
