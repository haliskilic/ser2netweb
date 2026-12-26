---
title: "Modbus RTU↔TCP ağ geçidi ve MQTT: genel bakış"
description: "Modbus ağ geçidi (tek RTU hattında birden çok master), MQTT'de, Home Assistant'ta ve Sparkplug B'de Modbus noktaları, MQTT'de seri satırlar: ser2netweb nasıl davranır."
---

**🌐 [Türkçe](modbus-mqtt.md) · [English](../../user-guide/modbus-mqtt.md)**

# Modbus ve MQTT: genel bakış

Bu sayfa genel bakıştır: Modbus RTU↔TCP ağ geçidinin, Modbus noktalarının, MQTT'nin ve Sparkplug B'nin nasıl davrandığı. Nokta nokta neyin yayımlanıp neyin kabul edildiği [MQTT, Modbus, Sparkplug B: başvuru](../MODBUS-MQTT.md) sayfasındadır.

- **Modbus ağ geçidi:** Modbus/TCP master'larını seri Modbus/RTU slave'lere köprüler —
  çoklu master, paylaşımlı bus'ta transaction serileştirme + transaction-id koruması,
  RTU yanıtı yanıt süresi içinde gelmezse `0x0B` (gateway-timeout) exception; süre, istek
  hatta tamamen gönderildikten sonra başlar ve eşleme formunun *Veri işleme* bölümünde
  ayarlanır (varsayılan 1 sn, 0,01–60 sn). Bir yanıt, başlığının söylediği uzunluğa
  ulaşınca biter (başlığı uzunluk vermeyen FC8, FC43 ya da kullanıcı tanımlı fonksiyon
  kodlarında hat 50 ms sessiz kalınca); USB adaptörlerin gecikmesi ya da Windows'un saati
  yanıtları bölmez. Yanıt isteğe uymalıdır (aynı fonksiyon ya da onun exception'ı, okunan
  adede uyan bayt sayısı, yazmanın yankısı); zamanında yanıt alamayan bir istekten sonra
  gateway, sıradaki isteği göndermeden önce hattın 250 ms'ye kadar (en çok yanıt süresi
  kadar) sessiz kalmasını bekler; geç gelen bir yanıt böylece sıradaki master'a ya da poll
  noktasına verilmez, atılır ve geç kalan slave loglanır. Daha da geç gelen bir yanıt, aynı
  fonksiyon ve uzunluktaki sonraki okumanın yanıtından ayırt edilemez; bu yüzden gateway,
  yanıtsız kalan bir istekten sonra böyle bir okumayı iki kez yapar ve yalnızca ikinci
  yanıtı alır (yazma hiçbir zaman iki kez gönderilmez: ikinci bir yanıt beklenir).
  Tekrar tekrar geç kalan bir slave yine de bir yanıtı kaydırabilir: yanıt süresini uzatın.
  Gönderileni yankılayan bir RS-485 adaptörü ilk okumada fark edilir ve yankısı, slave'in
  bir yazmaya verdiği yanıt sayılmaz. Port açıldıktan sonraki ilk istek tek bir coil ya da
  register yazmasıysa (FC5, FC6, FC22), gateway bunu anlamak için o adresi yazmadan önce bir
  kez okur (FC1 ya da FC3); slave bu okumayı reddedebilir. Yankı elle de ayarlanabilir ve raw
  eşlemelerden de ayıklanabilir: başvuru sayfasındaki
  [*Ağ geçidi ayarları*](../MODBUS-MQTT.md#ağ-geçidi-ayarları). Yanıt olmayan baytlar atılır;
  trace'te `ser>drop` olarak, konsolda ve hex görünümünde görünür. Broadcast (unit 0) bir
  yazma (FC5/6/15/16/22) hatta gönderilir ve 200 ms'lik dönüş beklemesinden (en çok yanıt
  süresi kadar) sonra bir slave'in vereceği yankıyla yanıtlanır; unit 0'a okuma hatta hiç
  gitmeden hemen `0x0B` alır. Seri port kaybolursa (USB adaptör çıkarıldığında)
  master'lar bu sürede hemen `0x0A` (gateway yolu yok) alır (o anda yanıt bekleyen istek
  de) ve port, her eşlemede olduğu gibi yeniden açılır (durum `reconnecting`, cihaz
  kayboldu/geri geldi bildirimleri).
  Master'lar diğer istemciler gibi kabul edilir (izinli IP'ler, max bağlantı: varsayılan 1,
  öncelikli
  IP'ler, eski-kullanıcıyı-at); **salt okunur** bir gateway okuma olmayan her isteği
  (FC5/6/15/16/22/23 gibi yazmalar, slave'i yeniden başlatan ya da susturan tanılama
  komutları, bilinmeyen fonksiyon kodları) hatta göndermeden `0x01` exception ile,
  uzunluğu fonksiyonunun söylediğinden farklı bir okuma isteğini de `0x03` ile yanıtlar.
  İsteği sıradayken bağlantısını kapatan bir master, max bağlantı sayısına katılmaz.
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
  bundan etkilenmez; ağ geçidinde
  [yanıt vermeyen unit'ler için ara](../MODBUS-MQTT.md#yanıt-vermeyen-unitler) ayarlıysa o
  geçerlidir. Her unit'in durumu status'ta (REST API) ve `/metrics`'te yer alır;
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
- **Tek hatta birden çok master** (3.13.0, her biri varsayılan kapalı):
  [yanıt vermeyen unit'lere ara verme](../MODBUS-MQTT.md#yanıt-vermeyen-unitler) (kapalı bir
  slave böylece diğerlerini bekletmez);
  [öne geçen istekler](../MODBUS-MQTT.md#öne-geçen-istekler);
  [TCP üzerinden RTU konuşan master'lar](../MODBUS-MQTT.md#tcp-üzerinden-rtu-konuşan-masterlar);
  az önce okunan register'lar için [bellekten yanıt](../MODBUS-MQTT.md#bellekten-verilen-yanıtlar).
  Eşlemenin Geçmiş sayfasındaki **Modbus** sekmesi
  [unit başına istatistikleri](../MODBUS-MQTT.md#unit-başına-istatistikler) gösterir.
- **Home Assistant** (3.13.0): **Home Assistant'a tanıt**, eşlemeyi, Modbus unit'lerini ve
  noktalarını ya da bir seri hattın son satırını orada MQTT keşfiyle gösterir
  ([adım adım](../use-cases/home-assistant.md)).
- **MQTT komutları (edge modu):** `/set` ve Sparkplug DCMD yazmaları geldikleri sırayla,
  tek tek yapılır ve hatta poll ile Modbus/TCP master'larıyla sırayla erişir;
  `.../set/result` cevapları da bu sırayı korur. Hat için en çok 32 yazma bekler: fazlası
  `error: busy` alır, sırası gelene kadar 10 sn'den uzun bekleyen bir yazma yapılmaz
  (`error: expired: …`). Sparkplug B'de böyle cevaplar yoktur: bir DCMD'nin bu iki nedenle
  yazılmayan noktaları son okunan değerleriyle DDATA olarak gönderilir ve loglanır. 64 KiB'tan büyük bir `/set` `error: too large: …` alır; 256 KiB'tan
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
  yalnızca yazılan bir nokta yapar: poll edilmez, yazıldıktan sonra geri okunmaz. Tamsayı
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
  Kesinti başına bir kez (aradaki kısa bir bağlantıda bir komut noktayı değiştirdiyse bir kez
  daha), yazma kuyruğu üzerinden ve noktanın sınırları içinde yazılır;
  unit yanıt vermezse 10 sn'de bir yeniden denenir. Loga yazılır, panoda ve durumda
  (`safe`) görünür, işaretlenmişse *Güvenli değerler yazıldı* bildirimi gönderilir; salt
  okunur bir eşleme hiçbir zaman yazmaz. Bu ayarlar yoksa ser2netweb kendiliğinden güvenli
  bir değer yazmaz; kendisi durmuşken ya da elektriği yokken de yazamaz.
  Bunun için heartbeat kullanın: host birkaç saniyede bir `/set` (ya da DCMD) ile bir
  holding register'a artan bir sayaç yazar, PLC'nin kendi mantığı (bir watchdog
  zamanlayıcısı) sayaç değişmez olunca çıkışları güvenli duruma alır. Cihazın kendi
  iletişim kaybı timeout'u tek başına yetmez, çünkü ser2netweb'in poll'u cihazla konuşmayı
  sürdürür. İkisinin ayrıntıları: [docs/tr/MODBUS-MQTT.md](../MODBUS-MQTT.md). Eşlemeyi durdurmak (onu değiştiren bir kayıt, yeniden başlatma ya da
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
  tablolar halinde, bir REST API örneğiyle:
  [`docs/tr/MODBUS-MQTT.md`](../MODBUS-MQTT.md).
- **MQTT yayınlama (opsiyonel):** seri satırlarını eşleme başına bir MQTT broker'ına
  yayınlar (host/port/topic/QoS/TLS/kimlik), retained birth/death durumuyla:
  `<topic>/status` broker'a her bağlanışta (yeniden bağlanınca da) `online`, eşleme
  durunca ya da broker bağlantıyı kaybedince (Last-Will) `offline` olur. Client ID boşsa
  broker yeni bağlantıyı kopan eskisiyle eşleştiremez ve eskisinin Will'ini yeni
  `online`'dan sonra yayınlayabilir (30 s'lik keepalive'ın 1,5 katına kadar bekler); bu
  yüzden `online` her bağlantıdan 50 s sonra bir kez daha gönderilir. Bağlantı her
  değiştiğinde loglanır (bağlanıyor, bağlandı, broker'ın verdiği nedenle reddedildi,
  hatasıyla bağlanamıyor — DNS, yanıt yok, TLS sertifikası — ve koptu; her sorun, değişene
  kadar bir kez; broker istemciyi alıp alıp düşürüyorsa üçüncüsünden sonra 15 dakikada bir); broker'ın reddettiği abonelikler ve bir topic'e ilk başarısız yayın da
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
  okunana kadar bir kez `{"value": null, …, "quality": "bad"}` gönderir.
  `paho-mqtt` gerektirir (opsiyonel; yoksa köprü normal çalışır). Bir satır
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

---

**Sonraki:** [Kurulum & Çalıştırma](install.md) · **İlgili:** [MQTT, Modbus, Sparkplug B](../MODBUS-MQTT.md) · [Örnek: MQTT ile Modbus RTU↔TCP ağ geçidi](../use-cases/modbus-gateway-mqtt.md) · [Örnek: Home Assistant](../use-cases/home-assistant.md) · [Özellikler](features.md)
