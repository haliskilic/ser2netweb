---
title: "Trafik içeriği uyarıları: metin ve bayt arama"
description: "Bir eşleme kendi trafiğinde bir metni, düzenli ifadeyi ya da hex baytları arar; eşleşme günlüğe yazılır, bildirim olarak gönderilir, trafik geçmişinde kalır."
---

**🌐 [Türkçe](content-alerts.md) · [English](../../user-guide/content-alerts.md)**

# Trafik içeriği uyarıları

Bir eşleme kendi trafiğinde bir metni, bir düzenli ifadeyi ya da hex baytları izleyebilir:
eşleme formunun **Alarmlar** bölümündeki **İçerik uyarıları** (en fazla 20 kural; REST
API'de `options.content_rules`). Bir eşleşme eşlemenin log'una (ve `all.log`'a) yazılır ve
o olay Ayarlar → *Bildirimler*'de (*Seri hatlar* altında) işaretliyse kısa bir alıntıyla
**Trafik içeriği eşleşti** (`content_match`) bildirimi olarak gönderilir. 3.6.1'den beri her
eşleşme, hattın trafik geçmişinde de eşleştiği trafiğin zamanında bir `content-match`
olayıdır (kural ve yön, alıntısız: 10 saniyede kural başına en fazla 10; bkz. [Seri ve ağ
hatlarının trafik geçmişi](line-history.md), hat olayları). CAN hatlarının kendi alarmları
vardır ([CAN hatları](can.md)).

- **Bir kural:** bir ad (boşsa bildirim onu deseniyle adlandırır), eşleşme türü — **Metin**
  (metin olduğu gibi, büyük/küçük harf fark eder), **Düzenli ifade** (Python sözdizimi; başa
  `(?i)` büyük/küçük harfi yok sayar) ya da **Hex baytlar** (`02 FF 10`, `02:ff:10`,
  `0x02 0xFF`, `02ff10`; en fazla 64 bayt) —, nereye bakılacağı (**Cihazın gönderdikleri**,
  **Cihaza gönderilenler** — bir istemci, web konsolu, MQTT, sorgu dizesi ya da
  eşlemenin açılış ve kapanış dizgeleri — veya **İki yön**; seriden seriye bir köprüde
  cihaz A portudur: A portunun ve B portunun gönderdikleri), **En sık bildirim aralığı**
  (1–86400 saniye, varsayılan 60) ve bir **Açık** kutusu. Bir metin ya da düzenli ifade en
  fazla 256 karakterdir (bir hex desen en fazla 320).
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
  karaktere kadar bir eşleşme satırın her yerinde bulunur. Sürüp giden bir eşleşme
  (`ERROR.*`) başladığı yerde bulunur ve uzandığı yere kadar bir kez sayılır; `$` ve satırın
  sonuna bakan diğer ifadeler 4096 karaktere kadar olan satırlarda kesindir. Hex baytlar ham baytlarda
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
  ya da uyku moduna geçmiş bir makinenin beklettiği süreç kuralın suçu değildir (toplu işi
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
  kaydedilene kadar canlıdır ([Canlı ve varsayılan ayarlar](live-settings.md));
  çalışan kurallar canlı olanlardır ve her saniye yeniden okunur. `config.json`'da saklanan
  ve kullanılamayan bir kural (elle yazılmış) kullanılmaz, eşlemenin log'u nedenini söyler;
  form ve REST API onu nedeniyle reddeder. 3.6.0'dan önceki bir sürüm `config.json`'u
  kaydederken kuralları atar; kuralı olmayan bir eşleme eskisi gibi yazılır.

---

**Sonraki:** [Microsoft 365 ile bildirim e-postası](alert-mail.md) · **İlgili:** [Özellikler](features.md) · [Seri ve ağ hatlarının trafik geçmişi](line-history.md) · [Trafik geçmişi](traffic-history.md)
