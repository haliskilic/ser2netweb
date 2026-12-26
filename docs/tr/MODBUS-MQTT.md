**🌐 [Türkçe](MODBUS-MQTT.md) · [English](../MODBUS-MQTT.md)**

# MQTT, Modbus noktaları ve Sparkplug B: başvuru

Bir eşlemenin MQTT broker'ına ne yayımladığı ve ondan ne aldığı, Modbus noktalarının nasıl
okunup yazıldığı ve bir Modbus ağ geçidinin Sparkplug B edge düğümü olarak nasıl göründüğü.
Rehberin [Modbus ve MQTT: genel bakış](kilavuz/modbus-mqtt.md) sayfası çevresindeki
davranışı anlatır (unit sağlığı, yazma kuyruğu, yazmalardaki
sınırlar); bu sayfa başvuru tablosudur. MQTT isteğe bağlı `paho-mqtt` paketini ister
(standalone çalıştırılabilir dosyalarda ve Docker imajında vardır).

Bir eşlemenin tek bir broker'a tek bir MQTT bağlantısı vardır (eşleme formunda **MQTT
yayınlama**, `config.json`'da ve REST API'de `mqtt`). Üzerinden ne gittiği eşlemeye bağlıdır:

| Eşleme | Yük biçimi | Ne yayımlar |
|---|---|---|
| raw / telnet / RFC 2217 (seri ↔ ağ) | düz | cihazın satırları; isteğe bağlı olarak `<topic>/tx` üzerinden yazma alır |
| okuma noktaları olan Modbus ağ geçidi (*edge modu*) | düz | nokta başına bir topic, komutlar `<point>/set` üzerinde |
| okuma noktaları olan Modbus ağ geçidi | Sparkplug B | bir edge düğümü, Modbus unit'i başına bir cihaz |

Aşağıda `<topic>`, eşlemenin **Ana topic**'idir (`mqtt.base_topic`). Seri ↔ seri bir
köprünün MQTT'si yoktur, okuma noktası olmayan bir Modbus ağ geçidinin de (ikisi de hiçbir şey
yapmayan ayarlar olarak loglanır).

## MQTT sürümü

Eşlemenin **MQTT sürümü** (`mqtt.protocol`) `"5"` değilse bağlantı MQTT 3.1.1 konuşur.
Topic'ler, payload'lar ve komutlar ikisinde de aynıdır; MQTT 5 şunları ekler:

| Ayar | `config.json` | Ne yapar | Varsayılan |
|---|---|---|---|
| **Temiz başlangıç (clean start)** | `mqtt.clean_start` | açık: broker her bağlantıda yeni bir oturum başlatır. Kapalı (işe yaraması için bir **İstemci kimliği (client ID)** ve bir oturum süresi gerekir): bağlantı yokken broker oturumu — abonelikleri ve onlara gelen QoS 1 mesajlarını — saklar | açık |
| **Oturum süresi (sn)** | `mqtt.session_expiry_s` | bağlantı bittikten sonra broker'ın oturumu ne kadar sakladığı; 0: hiç saklamaz | 0 |
| **Retained verinin ileti süresi (sn)** | `mqtt.message_expiry_s` | retained satırlar ve değerler (**Verileri retained yayınla**) bu ileti süresini taşır: broker birini yayımlandıktan o kadar süre sonra artık vermez; böylece sonradan bağlanan bir abone eski bir değeri güncel sanmaz. `<topic>/status`'ta, unit'lerin durumlarında ve komut cevaplarında yoktur. 0: hiçbir zaman | 0 |

- Temiz başlangıç kapalıyken, ağ geçidi yokken başka bir istemcinin QoS 1 ile yayımladığı bir
  `/set` (ya da bir `<topic>/tx`), ağ geçidi yeniden bağlandığında teslim edilir ve yazılır —
  oturum süresi dolana kadar. İstediğiniz tam olarak bu değilse temiz başlangıcı açık
  bırakın; yayımlayan taraf bunu kendi ileti süresiyle sınırlayabilir.
- Broker'ın reason code'ları eşlemenin log'unda adıyla yazılır ve durumunda tutulur
  (`status.mqtt`): `reason_code`, bağlantıyı reddeden CONNACK'in ya da broker'ın bağlantıyı
  bitirdiği DISCONNECT'in kodudur (`Not authorized (reason code 0x87)`,
  `Session taken over (reason code 0x8E)`), reddedilen bir abonelik nedeniyle loglanır,
  `rejected` da broker'ın hatayla yanıtladığı QoS 1/2 yayınları sayar (yetkisiz, kota
  aşıldı; her neden bağlantı başına bir kez loglanır).
- MQTT 5 üzerinde Sparkplug B, Sparkplug 3.0 spesifikasyonunun istediği gibi her zaman temiz
  başlangıçla ve oturum süresi 0 ile bağlanır; iki ayar o zaman kullanılmaz ve hiçbir şey
  retained olmadığı için ileti süresi de kullanılmaz.
- paho-mqtt 1.6 da MQTT 5 konuşur, ama broker'ın bir yayını neden reddettiğini ya da neden
  DISCONNECT gönderdiğini bildirmez (log o zaman bağlantının koptuğunu söyler); paho-mqtt
  2.x bildirir. MQTT 5'in istek / yanıt özellikleri (response topic, correlation data),
  topic alias'ları ve paylaşılan abonelikler (shared subscriptions) kullanılmaz.
- Üç ayar MQTT 3.1.1 ile hiçbir şey yapmaz (form ve log bunu söyler).

## Düz topic'ler

| Topic | Payload | Retained | QoS |
|---|---|---|---|
| `<topic>/status` | her bağlantıdan sonra `online`; Last Will olarak ve eşleme durduğunda `offline` | evet | eşlemeninki |
| `<topic>` (seri eşlemeler) | cihazın gönderdiğinin bir satırı, satır sonu olmadan (**Satır sonu**: LF, CR ya da ikisinden biri; boş satırlar gönderilmez) | **Verileri retained yayınla** ile | eşlemeninki |
| `<topic>/tx` (seri, **`<topic>/tx` mesajlarını cihaza yaz** ile) | alınır: seri porta olduğu gibi, TCP istemcilerinin verileri arasında tek parça halinde yazılır | — (retained bir kopya yok sayılır) | — |
| `<topic>/tx/result` | port aldığında `ok`, ya da `error: …` (salt okunur, çok uzun, meşgul, port açık değil) | hayır | eşlemeninki |
| `<topic>/<point>` (Modbus) | her okumada okunan değer (bkz. *Değerler*) | **Verileri retained yayınla** ile | eşlemeninki |
| `<topic>/<point>/set` (yazılabilir noktalar) | alınır: yazılacak bir değer (bkz. *Yazmalar*) | — (**Retained /set komutunu her bağlantıdan sonra yeniden uygula** işaretli değilse retained bir kopya yok sayılır) | 1 ile abone olunur |
| `<topic>/<point>/set/result` | her `/set`'in cevabı, geliş sırasıyla | hayır | 1, ya da daha yüksekse eşlemeninki |
| `<topic>/unit<N>/status` (**Her unit'in durumunu yayınla** ya da **Home Assistant'a tanıt** ile) | okunan her unit için `online` / `offline`, her değişiklikte ve her bağlantıdan sonra | evet | eşlemeninki |

Bir unit, art arda 3 okumada noktalarının hiçbirine yanıt vermediğinde (ya da seri portu o
kadar süre yok kaldığında) `offline` olur; eşleme dururken son durumunu korur, bu yüzden onu
`<topic>/status` ile birlikte okuyun.

Bir düzenlemenin denetlediği kurallar (form, REST API, içe aktarma, küme düzenlemesi): ana
topic ve nokta adları `+`, `#` ya da null karakter içeremez; hiçbir noktanın adı `status`
olamaz ya da topic'i başka bir noktanın `/set` veya `/set/result` topic'i (ya da, unit durumları
açıkken, `unit<N>/status`) olacak biçimde konamaz; aynı broker'daki iki etkin eşleme bir komut
topic'ini, bir client ID'yi ya da bir Sparkplug B edge düğümünü paylaşamaz. Bunlardan birine
uymayan kayıtlı bir eşleme yine de yüklenir, açılışta bir uyarıyla.

## Modbus noktaları

Her nokta, eşleme formundaki noktalar JSON'unda bir nesnedir (ya da **Noktaları alanlarla
düzenle** ile bir satır):

| Anahtar | Anlamı | Varsayılan |
|---|---|---|
| `name` | noktanın adı: `<topic>` altındaki topic'i, Sparkplug metriği | zorunlu |
| `unit` | RTU slave adresi, 1–247 (0 = broadcast: yazılır, hiç okunmaz; seri hattın ayırdığı 248–255 için uyarılır) | 1 |
| `fn` | 1 coil'ler, 2 discrete input'lar, 3 holding register'lar, 4 input register'lar | 3 |
| `address` | ilk coil / register, hattaki gibi **0 tabanlı** (register 40001, `"fn": 3, "address": 0`'dır) | 0 |
| `dtype` | `uint16`, `int16` (1 register); `uint32`, `int32`, `float32` (2); `uint64`, `int64`, `float64` (4); `string` (`length` register); `bool` (bir coil, bir discrete input ya da bir register'ın tek bir `bit`'i) | `uint16` |
| `word_order` | cihazın bir değerin baytlarını nasıl dizdiği: `ABCD` (önce yüksek register, Modbus geleneği), `CDAB` (önce düşük register: birçok sayacın "word swap"i), `BADC`, `DCBA`; bir string için: `ABCD` ya da `BADC` | `ABCD` |
| `bit` | fn 3 ya da 4'te `"dtype": "bool"` ile: hangi bit, 0 (en düşük anlamlı) ile 15 arası | — |
| `length` | bir `string`'in register sayısı, 1–125 (her biri iki karakter; bir NUL'da biter, sondaki boşluklar atılır) | — |
| `scale` | yayımlanan değer = ham × scale (0 ya da 1: ölçeklenmez) | 1 |
| `writable` | MQTT yazabilir (coil'ler ve holding register'lar; string değil, bit değil) | false |
| `min`, `max`, `allowed` | MQTT'nin yazabileceği değerler (noktanın kendi biriminde, yayımlandığı gibi); bunların dışındaki bir yazma reddedilir | sınır yok |
| `poll` | `false`: yalnızca yazılan bir nokta (bir komut register'ı); poll edilmez, yazma geri okunmaz (adresi yalnızca [yankılayan bir adaptörü anlamak için](kilavuz/modbus-mqtt.md) okunur) | true |
| `pulse_ms` | yazılabilir bir coil: true yazıldıktan bu kadar milisaniye sonra false yazılır, 50–600000 (bkz. *Darbeler*) | — |
| `safe_value`, `safe_after_s` | yazılabilir bir nokta: broker (ya da Sparkplug primary host'u) o kadar saniye, 1–86400, yokken yazılan değer (bkz. *Güvenli değerler*) | — |
| `unit_of_measurement`, `device_class`, `state_class` | yalnızca Home Assistant için (bkz. *Home Assistant*): `°C`, `temperature`, `measurement` | — |

```json
[
  {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32", "word_order": "CDAB"},
  {"name": "energy_wh",   "unit": 1, "fn": 3, "address": 100, "dtype": "uint64"},
  {"name": "alarm",       "unit": 1, "fn": 3, "address": 20, "dtype": "bool", "bit": 3},
  {"name": "setpoint",    "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
   "writable": true, "min": 5, "max": 80},
  {"name": "pump",        "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": true}
]
```

**Bu noktaları şimdi oku** (çalışan bir ağ geçidinin formunda) noktaları yazıldığı gibi,
kaydetmeden ve yayımlamadan okur. **Komşu noktaları tek istekle oku** (blok okuma, varsayılan
kapalı) bir unit'in aynı fonksiyondaki birbirine yakın noktalarını tek istekle okur (en çok
125 register ya da 2000 coil; iki nokta arasında verilen sayıya kadar kullanılmayan register
olabilir).

## Değerler

| `mqtt.value_format` | `<topic>/<point>` payload'ı |
|---|---|
| `text` (varsayılan) | yalnızca değer: bir bit için `1` / `0`, tamsayı rakamlarla, ondalıklı sayı Python'un yazdığı gibi (`21.5`; bir ölçek `1.2000000000000002` verebilir), string olduğu gibi |
| `json` | `{"value": 21.5, "ts": 1767225600000, "quality": "good"}`: `ts` epoch'tan beri ms cinsinden okuma zamanıdır, bit `true` / `false`, NaN ya da sonsuz `null`'dur |

Başarısız bir okuma `text` ile hiçbir şey yayımlamaz; `json` ile nokta (ve offline olan bir
unit'in her noktası) bir kez `"value": null, "quality": "bad"` ile yayımlanır (QoS 0'da,
okuma hâlâ başarısızken broker'a yeniden bağlanılınca bir kez daha), okununca yeniden.

## Yazmalar

`<topic>/<point>/set` üzerindeki bir mesaj o tek noktayı yazar, cevabı da
`<topic>/<point>/set/result`'a gider:

| Nokta | Payload | Modbus isteği |
|---|---|---|
| coil (fn 1) | `1` / `0`, `true` / `false`, `on` / `off` | FC5 |
| holding register, 16 bitlik tip | bir sayı: `42`, `-3`, `0x2A`, `21.5`, `2.15e1` (tamsayı bir tip kesirli kısmı yuvarlar, eşitlikte çifte) | FC6 |
| holding register, 32 ya da 64 bitlik tip | noktanın tipine ve kelime sırasına göre kodlanan bir sayı | FC16 (kendi register'larına) |
| JSON istek | `{"value": 21.5, "id": "abc"}` (`id`: isteğe bağlı, en çok 64 karakterlik bir metin ya da bir tamsayı) | yukarıdaki gibi |

| Cevap | Ne zaman |
|---|---|
| `ok` | yazıldı; nokta geri okunur ve yayımlanır |
| `error: …` | reddedildi ya da başarısız oldu: `mapping is read-only`, `busy` (zaten 32 yazma bekliyor), `expired: …` (hat için 10 sn'den uzun bekledi), `too large: …` (64 KiB'tan büyük), `min` / `max` / `allowed` dışında, bir slave exception'ı, `no reply from unit N within T s` |
| `{"id": "abc", "ok": true, "value": 21.5}` | yazılan bir JSON istek (`value`: geri okunan değer, okunamazsa `null`) |
| `{"id": "abc", "ok": false, "error": "…"}` | yazılmayan bir JSON istek |

Değer noktanın kendi birimindedir: `"scale": 0.1` ile `/set` `21.5`, register'a ham değer
215'i yazar. Bir JSON liste ya da başka her metin reddedilir (`error: not a number: …`): bir
komut yalnızca gönderildiği noktayı yazar, fazlasını değil. Unit 0'daki bir noktaya yazma her
slave'e giden bir broadcast'tir ve geri okunmaz. Yazmalar geliş sırasıyla, tek tek, okumalar ve
Modbus/TCP master'larının istekleri arasında yapılır.

## Darbeler

`"pulse_ms": 500` verilen yazılabilir bir coil bir basmalı butondur: true yazılmasının (bir `/set`, bir
Sparkplug DCMD) ardından, slave onu onayladıktan 500 ms sonra false yazılır.

```json
{"name": "start", "unit": 2, "fn": 1, "address": 8, "dtype": "bool", "writable": true, "pulse_ms": 500}
```

- İkinci yazma kendi başına bir istektir (FC5) ve hatta her istek gibi sırasını bekler: darbe
  sırasında okumalar, diğer yazmalar ve Modbus/TCP master'ları sürer; yoğun ya da yavaş bir
  hatta coil, darbe süresi artı hattı bekleme süresi kadar açık kalır.
- `/set` coil açıldığında cevaplanır (`ok`), coil geri okunur ve yayımlanır (`1`); kapanınca
  değer yeniden yayımlanır (`0`).
- Darbe sırasında gelen ikinci bir true darbeyi baştan başlatır (ondan bir tam darbe sonra tek
  bir false gelir; ilk darbe, ikinci true hattayken bitse de); bir false darbeyi
  bitirir.
- Darbe sırasında duran, yeniden başlayan ya da kaydedilen bir eşleme, seri portu kapatmadan
  önce hemen false yazar. Yanıtı gelmeyen (ama isteği gönderilmiş) bir true yazmasının ardından
  da yine false yazılır.
- Yazılamayan bir false (unit yanıt vermiyor, seri port yok) yeniden denenir: yarım saniye
  arayla üç kez, sonra yazılana kadar 10 sn'de bir (üçüncü denemeden sonra log coil'in hâlâ
  AÇIK olabileceğini, yazılınca da bunu söyler). Bir durdurma ona yarım saniye arayla üç
  deneme daha verir (sürmekte olan bütün darbeler için en çok 10 sn) ve log hâlâ AÇIK
  olabilecek bir coil'i adıyla yazar.
- Darbe sırasında servis öldürülürse ya da makinenin elektriği giderse yardımcı olamaz: bunun
  önemli olduğu yerde darbeyi cihazın kendisi zamanlasın.
- Coil'e yazan Modbus/TCP master'ları, yazma sınırlarında olduğu gibi, bundan etkilenmez.

## Güvenli değerler

`safe_value` ve `safe_after_s` verilen yazılabilir bir noktaya, ona artık kimse komut
veremediğinde bu değer yazılır:

```json
{"name": "setpoint", "unit": 2, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
 "writable": true, "min": 5, "max": 80, "safe_value": 20, "safe_after_s": 60},
{"name": "pump", "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": true,
 "safe_value": false, "safe_after_s": 30}
```

- "Kimse", broker bağlantısıdır: bağlantı `safe_after_s` saniye boyunca yoksa nokta yazılır.
  **primary host ID**'si olan bir Sparkplug B düğümü bunun yerine o host'a bakar: STATE'inin
  o kadar süre offline demesine ya da broker bağlantısının o kadar süre yok olmasına. Haber
  vermeden kopan bir bağlantıyı (çekilen bir kablo, kaybolan bir router) MQTT keepalive
  (30 sn) en geç bir dakika sonra fark eder; süre o andan sayılır.
- Bir kesinti ilk kopuştan sayılır. Geri gelen bir bağlantı, 10 sn (ya da daha kısaysa
  eşlemenin noktalarının en uzun `safe_after_s` süresi) boyunca ayakta kalınca kesintiyi
  bitirir; istemciyi alıp bundan önce yeniden düşüren bir broker (aynı client ID'li başka bir
  istemci, bir yetkilendirme eklentisi, çökme döngüsündeki bir broker) baştan sona yok
  sayılır. Bağlantı ayaktayken hiçbir güvenli değer yazılmaz: süresi o sırada dolan bir nokta,
  bağlantı yeniden koptuğunda yazılır.
- Süre eşlemenin başlangıcından da işler: başlayan (ya da kaydedilen; kayıt onu yeniden
  başlatır) ve `safe_after_s` içinde broker'ına ulaşamayan ya da primary host'unu online
  göremeyen bir ağ geçidi güvenli değerleri yazar.
- Her nokta kesinti başına bir kez (kesintiyi bitirmeye yetmeyecek kadar kısa bir bağlantıda
  bir komut onu değiştirdiyse, bir sonraki kopmadan `safe_after_s` sonra bir kez daha), yazma kuyruğundaki sırasıyla yazılır (her yazma gibi geri
  okunur). Değer noktanın alabileceği bir değer olmalıdır: tipine ve aralığına uygun (ölçekten
  sonra) ve `min` / `max` / `allowed` içinde (bir düzenleme başkasını reddeder; kayıtlı böyle
  bir değer kullanılmaz, açılışta log'a bir uyarı yazılır). Başarısız olan bir yazma (unit yanıt
  vermiyor, port yok) çalışana ya da broker geri gelene kadar (kalıcı olarak, bkz. yukarı)
  10 sn'de bir yeniden denenir. Zamanında geri gelirse hiçbir şey yazılmaz. Sonrasında nokta,
  bir komut onu değiştirene kadar güvenli değeri korur.
- Loglanır (`wrote 'setpoint' = 20 (… from its safe value: no broker for 60 s)`), panoda ve
  durumda gösterilir (`status.safe`: `state` ok / waiting / applied, `since` ve nokta başına
  `written`, `error`) ve **Güvenli değerler yazıldı** bildirimi (`safe_values`, Ayarlar →
  Bildirimler'de işaretlenmedikçe kapalı) bunu haber verir.
- Salt okunur bir eşleme hiçbir zaman güvenli değer yazmaz (log'u açılışta bunu söyler).
- `pulse_ms` verilmiş bir coil'in güvenli değeri yalnızca false olabilir.
- Göremediği şeyler: bağlı olan bir broker'ın arkasındaki uygulamanın çalışmaması (düz MQTT'de
  böyle bir sinyal yoktur; Sparkplug'ın primary host'unda vardır) ve ser2netweb'in kendisinin
  durmuş ya da elektriksiz olması. Bunlar için bir heartbeat register'ı ve PLC'nin kendi
  watchdog'unu kullanın (rehberin [*Modbus ve MQTT*](kilavuz/modbus-mqtt.md) sayfasında *MQTT komutları*).

## Sparkplug B

**Yük biçimi** *Sparkplug B (edge düğümü)* ile ağ geçidi bir edge düğümüdür (Sparkplug
3.0 topic ad alanı `spBv1.0`); ana topic verisi için kullanılmaz, ama MQTT'si açık bir eşleme
yine de bir ana topic ister.

| Sparkplug | ser2netweb |
|---|---|
| grup ID'si (group ID) | **Sparkplug grup ID'si** (`mqtt.sparkplug_group_id`), varsayılan `ser2net` |
| edge düğüm ID'si (edge node ID) | **Sparkplug edge düğüm ID'si**, ya da `/`, `+`, `#`, boşluklar ve kontrol karakterleri `_` yapılmış eşleme adı |
| cihaz (device) | okuma noktaları olan her Modbus unit'i için bir tane: `unit<N>` (`unit1`, …) |
| metrik (metric) | bir nokta, adıyla (alias yok) |
| veri tipi (datatype) | `uint16` UInt16, `int16` Int16, `uint32` UInt32, `int32` Int32, `uint64` UInt64, `int64` Int64, `float32` Float, `float64` Double, `string` String, `bool` Boolean; ölçeklenmiş bir sayı (0 ya da 1 dışında bir scale) Double'dır |
| düğüm metrikleri (node metrics) | `bdSeq` (Int64) ve `Node Control/Rebirth` (Boolean) |

| Topic | Ne |
|---|---|
| `spBv1.0/<group>/NBIRTH/<node>` | her bağlantıdan sonra, `bdSeq` ile (seq 0) |
| `spBv1.0/<group>/NDEATH/<node>` | Last Will (QoS 1) ve eşleme durduğunda |
| `spBv1.0/<group>/DBIRTH/<node>/unit<N>` | NBIRTH'ten sonra, unit'in her noktası (son değer ya da null); offline bir unit yanıt verdiğinde yeniden |
| `spBv1.0/<group>/DDATA/<node>/unit<N>` | her okumada, değeri değişen noktalar (report by exception), QoS 0, her biri okunduğu anla damgalı |
| `spBv1.0/<group>/DDEATH/<node>/unit<N>` | yanıt vermeyi kesen bir unit (3 okuma) |
| `spBv1.0/<group>/DCMD/<node>/unit<N>` | alınır: o unit'in yazılabilir bir noktasının adını taşıyan bir metrik yazılır; nokta geri okunur ve değişmiş olsun olmasın bir DDATA ile gönderilir |
| `spBv1.0/<group>/NCMD/<node>` | alınır: `Node Control/Rebirth` = true birth'leri yeniden gönderir (en sık 2 sn'de bir) |
| `spBv1.0/STATE/<host id>` (ve eski `STATE/<host id>`) | **Sparkplug primary host ID'si** ile: birth'ler yalnızca o host online dediği sürece gider |

`bdSeq` yeniden başlatmalardan sonra kaldığı yerden sayar (`data/sparkplug-bdseq.json`).
Sparkplug verileri ve komutları hiçbir zaman retained değildir; retained bir NCMD / DCMD yok
sayılır.

## Home Assistant

**Home Assistant'a tanıt** ile (`mqtt.ha_discovery`, varsayılan kapalı; 3.13.0'dan beri) düz
biçimdeki bir eşleme kendini Home Assistant'ın MQTT keşfiyle (discovery) tanıtır.
[Home Assistant'ta Modbus cihazları ve seri hatlar](use-cases/home-assistant.md) örneği bunu
adım adım anlatır.

| Topic | Payload | Retained | QoS |
|---|---|---|---|
| `<prefix>/device/<instance id>_<mapping id>/config` | eşlemenin cihazı: bağlantısı, bir seri hattın son satırı | evet | 1 |
| `<prefix>/device/<instance id>_<mapping id>_u<N>/config` | bir Modbus unit'inin cihazı: yanıt verip vermediği ve noktaları | evet | 1 |
| `<prefix>/status` | alınır: `online` (Home Assistant başladı) ikisini de 1–5 sn sonra yeniden gönderir | — | 1 ile abone olunur |

`<prefix>`, `mqtt.ha_prefix`'tir (`homeassistant`); ana topic önekin kendisi olamaz. Bir varlığın
kimliği kurulumun kimliğinden, eşlemenin kimliğinden, unit'ten ve noktanın adından oluşur. Home
Assistant yukarıdaki topic'leri okur ve `<topic>/<point>/set`'e yazar; unit'lerin durumlarının
`mqtt.unit_status` ile olduğu gibi yayımlanması dışında bir şey eklenmez. Tanıtılanlar
`data/ha-discovery.json`'da tutulur ve artık istenmediğinde geri alınır. Sparkplug B ile yoktur.

## Ağ geçidi ayarları

Ağ geçidinin, istekleri dönüştürmenin dışında seri hatta yaptıkları. Hepsi isteğe bağlıdır;
yükseltmeden sonra hiçbirine dokunmazsan ağ geçidi eskisi gibi davranır.

### Adaptörün yankısı

İki telli RS-485 adaptörlerinin çoğu gönderdiği her baytı geri yollar. Ağ geçidinde bu yankı,
slave'in tek bir coil ya da register yazmasına verdiği yanıtın tıpatıp aynısıdır; bu yüzden
yanıt sanılmamalıdır. Eşlemenin *Seri hat* bölümünde, *RS-485* altındaki **Adaptör gönderileni
geri yolluyor (yankı)** (`serial.advanced.local_echo`):

| Değer | Modbus ağ geçidi | Diğer eşlemeler |
|---|---|---|
| **Otomatik** (`auto`, varsayılan) | ağ geçidi yankıyı ilk okumada fark eder; ilk istek tek bir coil ya da register yazmasıysa o adresi önce bir kez okur | yankı eskisi gibi iletilir |
| **Evet** (`on`) | her isteğin kopyası, ilk istekten başlayarak ve o ek okuma yapılmadan ayıklanır; tanılama istekleri (FC8) için de geçerlidir | yazılanın bir kopyası; istemcilere, konsola, MQTT'ye ya da diğer porta gitmeden ayıklanır |
| **Hayır** (`off`) | yankı aranmaz: adaptörün yankısı yoksa ve yazmadan önceki ek okumayı istemiyorsan bunu seç | yankı iletilir |

Yankı varsa pano, eşlemenin durumunun altında *adaptör gönderileni yankılıyor* yazar (durumda
`echo`), trace'te de `ser>echo` olarak görünür. Trafik geçmişi yankıyı adıyla saklar; yeniden
oynatma, çözülmüş Modbus çerçeveleri ve yapay zekâ asistanları onu atlar. Adaptöre uymayan bir
ayar log'a yazılır:
**Evet** seçili ama yankı yoksa tekli yazmalar `0x0B` exception alır; **Hayır** seçili ama yankı
varsa, hatta olmayan bir slave'e yazma yapılmış gibi bildirilir.

Ağ geçidi dışında **Evet**'in sınırları: yankıyı, rastlantıyla aynı baytları gönderen bir
cihazdan ayıran hiçbir şey yoktur; yankısı olmayan bir adaptörde ya da
yankı kaybolduğunda, kendisine gönderilenin aynısıyla yanıt veren bir cihazın yanıtı kaybolur. Her
yazma için en çok bir kopya ayıklanır ve bu kopya, baytlar hatta çıktıktan yarım saniye sonrasına
kadar, arada başka bir şey yazılırsa saniyenin onda biri kadar aranır: daha geç gelen bir yankı
iletilir. Bozuk gelen bir yankı olduğu gibi iletilir, sonrakiler yeniden bulunur; dört
bayttan kısa yazmalarda ondan sonraki bazı yankılar da iletilebilir. Seri-seri bir eşlemede
her portun ayarı ayrıdır.

### Yanıt vermeyen unit'ler

Hat aynı anda tek istek taşır; bu yüzden kapalı bir slave'e giden her istek, yanıt süresi
boyunca herkesi bekletir. *Veri işleme* bölümündeki **Yanıt vermeyen unit için ara (sn)**
(`options.modbus_holdoff_s`, 1–600; varsayılan 0 kapalıdır) bunu sınırlar: bir unit'e art arda
giden üç istek yanıtsız kalınca, istekleri kim göndermiş olursa olsun, master'lar bu unit için o
kadar saniye boyunca hattı hiç kullanmadan hemen `0x0B` exception alır. Süre dolunca gelen ilk
istek unit'e yeniden sorulur; yanıt gelmezse yeni bir ara başlar, herhangi bir yanıt (slave'in
kendi exception'ı da) arayı bitirir. MQTT yazmaları, bir darbenin kapatma yazması, güvenli
değerler, poll ve broadcast'ler her zaman hatta gider.

Pano ara verilen unit'leri gösterir, log aranın başladığını ve bittiğini yazar. Durumda `units`
içindeki her unit için `held_until` ve `held_requests` bulunur; bu ayar açıkken yalnızca
master'ların sorduğu unit'ler de, bir kez yanıt verdikten sonra, orada listelenir
(`"polled": false`). `/metrics`'te `ser2net_modbus_unit_held_off` ve
`ser2net_modbus_unit_held_requests_total` vardır.

Sınırlar: yalnızca arada bir yanıt veren yavaş bir slave'e de, çalıştığı hâlde ara verilir; önce
yanıt süresini uzat. Bir master'ın ara verilen bir unit'e yazması denenmeden reddedilir (`0x0B`).
Geri gelen bir unit ancak ara bitince fark edilir; poll ya da bir MQTT yazması varsa daha erken.

### Öne geçen istekler

İstekler hattı geliş sırasıyla bekler. Birden çok master varsa bir yazma, her birinin bir
okumasının arkasında kalabilir. *Veri işleme* bölümündeki **Öne geçen istekler**
(`options.modbus_urgent`) bazılarını bekleyen diğerlerinin önüne alır:

| Değer | Öne geçen |
|---|---|
| **Yok** (`""`, varsayılan) | hiçbiri: geliş sırasıyla |
| **Yazmalar** (`writes`) | okuma olmayan her istek: bir master'ınki, MQTT ya da Sparkplug B yazması, bir darbenin kapatma yazması, güvenli değer (ardından gelen geri okuma değil) |
| **Yüksek öncelikli master'larınkiler** (`priority-masters`) | **Yüksek öncelikli istemci IP'leri**'nden (`network.priority_client_ips`) gelen master'ların istekleri, okumalar da |
| **İkisi de** (`both`) | ikisi birden |

Art arda dört öncelikli istekten sonra diğerlerinden birine sıra gelir; böylece poll sürer. Bu
ayara ihtiyaç olup olmadığını durum gösterir: `bus.wait_ms` ve `bus.wait_max_ms`, son bir
dakikada isteklerin hattı beklediği sürenin ortancası ve en uzunudur.

Sınırlar: hattaki istek yarıda kesilmez; öncelikli istek de onun bitmesini, yanıt vermeyen bir
slave'de yanıt süresine kadar bekler (bkz. *Yanıt vermeyen unit'ler*). Yalnızca poll ya da tek
master varsa bir şey kazandırmaz. İsteklerini tek bağlantıdan art arda gönderen bir master'ın
yanıtları yine o sırayla gelir.

### TCP üzerinden RTU konuşan master'lar

Bazı yazılımlar ağdan CRC'li RTU çerçeveleri gönderir (Home Assistant'ın `rtuovertcp` türü,
seri port sunucuları için yazılmış programlar). *Veri işleme* bölümündeki **Master'lar ne
konuşuyor** (`options.modbus_client_framing`):

| Değer | Master'lar |
|---|---|
| **Modbus/TCP** (`tcp`, varsayılan) | yalnızca Modbus/TCP |
| **TCP üzerinden RTU** (`rtu`) | yalnızca CRC'li RTU çerçeveleri |
| **İkisi de** (`auto`) | her bağlantıda ilk istekten anlaşılır, sonra öyle kalır |

İki tür de hattı yan yana kullanır; unit map, salt okunur, ağ geçidinin verdiği exception'lar
(yanıt vermeyen slave için `0x0B`, port yokken `0x0A`) ve geri kalan her şey aynıdır. RTU'da bir
broadcast, seri hatta olduğu gibi yanıtsız kalır. CRC'si yanlış bir çerçeve bağlantıyı kapatır.
Bir master RTU konuşuyorsa bunu log yazar ve trafik geçmişindeki oturumunda `framing` `rtu`
olur; **Modbus/TCP** seçili bir ağ geçidi de RTU çerçevesi alınca bunu log'una yazar.

Sınırlar: RTU'da transaction id yoktur; vazgeçip yeniden soran bir master geç gelen yanıtı
yenisinin yanıtı sanabilirdi. Bu yüzden ağ geçidi, o master'dan daha yeni bir şey gelmişse yanıtı
göndermez; istek yine de yerine getirilmiştir: log, unit'e giden her yazmanın sonucunu yazar
(okumalar ve hiç gönderilmeyen yazmalar dakikada bir yazılır), master'ın oturumunun
sonunda da böyle yanıtların sayısı bulunur (`unsent`). Master'ın zaman aşımını ağ geçidinin yanıt
süresinden uzun tutun ve diğer master'ları bekleyeceği süreyi de ekleyin. Yanıtları beklemeden istek
gönderen bir master bu yüzden yalnızca sonuncunun yanıtını alır: her yanıtı beklemeli ya da
Modbus/TCP kullanmalıdır. Uzunluğu bilinmeyen bir fonksiyon kodunun isteği, master
50 ms durunca biter: hemen arkasından başka istek göndermeyin. **İkisi de** seçiliyken,
RTU isteğine dönüşebilecek bir ilk isteğin devamı beklenir ve istek 3 sn içinde tamamlanmazsa
bağlantı kapatılır; ilk baytları bir RTU isteği gibi (yaklaşık 65.536'da bir) ya da onun başı gibi
okunan (örneğin transaction id 16, unit 12) bir Modbus/TCP bağlantısı böylece bir kez yanlış
okunabilir ya da kapatılabilir. Çok kısa bir ilk istekte (FC7, FC11, FC17, kısmen FC24 ya da
kullanıcı tanımlı bir fonksiyon) bu, unit ne olursa olsun, düşük baytı 22 ya da 23 olan her
transaction id'de olur. RTU konuşan master yoksa **Modbus/TCP**'yi seçin. UDP üzerinden RTU desteklenmez.

### Bellekten verilen yanıtlar

Bir SCADA, Home Assistant ve bir kayıt programı aynı register'ları okuyorsa her okuma hatta sıra
bekler. *Veri işleme* bölümündeki **Yanıtı yeniden kullanma süresi (ms)**
(`options.modbus_cache_ms`, 50–60000; varsayılan 0 kapalıdır) açıkken; başka bir master'ın ya da
poll'un bu süre içinde okuduğu coil, giriş ya da register'ları (FC1–FC4) okuyan bir master o
yanıtı hemen, hat kullanılmadan alır. Aynı anda hattı bekleyen eşit istekler tek yanıtı paylaşır.

- Yanıt, istenenin tamamını içeren tek bir önceki yanıttan alınır, birkaçından birleştirilmez;
  böylece 32 bitlik bir değerde iki ayrı okuma karışmaz.
- Unit'e giden ve okuma olmayan her istek (bir master'ın ya da MQTT'nin yazması, darbe, güvenli
  değer), sonucu ne olursa olsun, o unit için tutulanları siler; bir broadcast ya da portun
  yeniden açılması hepsini siler.
- Exception'lar ve gelmeyen yanıtlar tutulmaz, ayarlanan süreden eski hiçbir şey verilmez: böyle
  bir okuma slave'e gider ve slave yanıt vermezse `0x0B` alır.
- Poll, MQTT yazmasından sonraki geri okuma ve **Bu noktaları şimdi oku** her zaman slave'e sorar.

Bu yolla yanıtlanan okumaları durumda `bus.from_memory`, `/metrics`'te
`ser2net_modbus_from_memory_total` sayar; hatta bir şey gitmediği için trafik geçmişinde
kayıtları yoktur (kaç tane olduğu master'ın oturumunda yazar).

Sınırlar: bir master, ayarlanan süre kadar eski bir değer alabilir; kontrol döngüsünün
gerektirdiğinden kısasını seçin. Okununca değişen register'lar (okununca sıfırlanan sayaçlar, alarm
mandalları) varsa kapalı bırakın: ikinci master değişikliği fark etmez, ilki de değeri iki kez alır.
Bir panelden ya da hattaki başka bir cihazdan yapılan yazmayı ağ geçidi göremez.

### Unit başına istatistikler

Sorun hangi slave'de ya da hangi kabloda? Bir ağ geçidinin *Geçmiş* panelindeki (satırın
**Geçmiş** düğmesi) **Modbus** sekmesi, hatta giden isteklerin sonucunu unit başına, en kötüsü
başta olacak şekilde listeler: iyi yanıtlar, koduna göre exception'lar, yanıtsız kalan istekler,
bozuk yanıtlar (yarım kalmış, CRC'si yanlış ya da başka bir şeyin yanıtı: çoğu zaman kablo,
sonlandırma direnci ya da aynı adresli iki cihaz), yanıt süresi dolduktan sonra gelenler ve yanıt
zamanı. Üstünde hattın son bir dakikadaki doluluğu, isteklerin hattı ne kadar beklediği ve
*Bellekten verilen yanıtlar* açıksa kaç isteğin böyle yanıtlandığı yazar. **Saymaya baştan
başla** (operatörler) tabloyu sıfırlar; örneğin bir kabloyu değiştirdikten sonra kullanın.

Unit'ler, unit map uygulandıktan sonra hatta kullanılanlardır; poll edilmeleri gerekmez. Bir kez
bile yanıt vermeyenler *hiç yanıt vermedi* satırında toplanır; böylece bütün adresleri tarayan
bir master tabloyu doldurmaz. Hat kullanılmadan yanıtlanan istekler, broadcast'ler ve port
gidince yarıda kalan bir istek sayılmaz.

Aynı sayılar `GET /api/v1/status` içinde (`bus`) ve `/metrics`'te bulunur:

| Metrik | Ne |
|---|---|
| `ser2net_modbus_requests_total{unit,result}` | sonucuna göre istekler: `ok`, `exception`, `no-reply`, `damaged` |
| `ser2net_modbus_exceptions_total{unit,code}` | koduna göre exception yanıtları |
| `ser2net_modbus_late_replies_total{unit}` | yanıt süresi dolduktan sonra gelen yanıtlar |
| `ser2net_modbus_response_seconds{unit}` | yanıt zamanlarının histogramı, 10 ms ile 5 sn arası |
| `ser2net_modbus_bus_busy_seconds_total` | hattın kullanıldığı süre |

Sınırlar: süreler buradan görüldüğü gibidir, isteğin sonundan yanıtın sonuna kadar; bir USB
adaptör 16 ms'ye kadar ekler. Sayılar bellekte tutulur: eşlemeyle birlikte yeniden başlar.

## REST API ile bir Modbus ağ geçidi

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://ser2netweb.example.com:8080/api/v1/mappings -d '{
  "name": "line-3-plc",
  "serial": {"port": "/dev/ttyUSB0", "baudrate": 19200, "parity": "E"},
  "network": {"mode": "server", "protocol": "modbus", "bind_ip": "0.0.0.0", "port": 1502},
  "options": {"modbus_response_timeout_s": 0.5, "modbus_unit_map": {"255": 1}},
  "mqtt": {"enabled": true, "host": "broker.example.com", "port": 8883, "tls": true,
           "username": "line3", "password": "change-me", "base_topic": "plant/line3",
           "qos": 1, "value_format": "json", "unit_status": true},
  "modbus_poll": {"interval_s": 5, "points": [
    {"name": "temperature", "unit": 1, "fn": 4, "address": 0, "dtype": "float32"},
    {"name": "setpoint", "unit": 1, "fn": 3, "address": 10, "dtype": "int16",
     "scale": 0.1, "writable": true, "min": 5, "max": 80}]}
}'
```

Sparkplug B için `mqtt`'ye `"payload_format": "sparkplug_b"` (ve isteğe bağlı olarak
`"sparkplug_group_id"`, `"sparkplug_node_id"`, `"sparkplug_primary_host_id"`) ekleyin.
Home Assistant için `"ha_discovery": true` (ve isteğe bağlı `"ha_prefix"`) ekleyin.
MQTT 5 için `"protocol": "5"` (ve isteğe bağlı olarak `"clean_start"`, `"session_expiry_s"`,
`"message_expiry_s"`) ekleyin.
`GET /api/v1/openapi.json` her alanı varsayılanıyla listeler; `GET /api/v1/status` her
noktanın son değerini, ne zaman okunduğunu ve son okumasının neden başarısız olduğunu, her
unit'in durumunu, MQTT bağlantısının durumunu ve güvenli değerlerinkini (`safe`) verir.

## Sınırlar

- Eşleme başına tek broker, dolaşılacak bir broker listesi yok; broker ya da Sparkplug primary
  host'u yokken hiçbir şey saklanmaz (store and forward yok). ser2netweb bağlı değilken
  yayımlanan bir komut sonradan iletilmez; kendinizin açtığı iki istisna vardır: saklanan bir
  MQTT 5 oturumu (**Temiz başlangıç** kapalı, bkz. *MQTT sürümü*) ve **Retained /set komutunu
  her bağlantıdan sonra yeniden uygula** ile retained bir `/set`.
- Düz değerler değişsin değişmesin her okumada yayımlanır; yalnızca Sparkplug B değişiklikte
  raporlar (report by exception).
- Metin olarak bir ondalıklı sayı, ölçeklenmiş değerin Python'daki en kısa gösterimidir,
  cihazın hassasiyetine yuvarlanmaz (`1.2000000000000002`): tüketicide yuvarlayın ya da
  ölçeklenmemiş bir nokta kullanın.
- Güvenli değer yalnızca güvenli değeri olan bir nokta için (*Güvenli değerler*) ve yalnızca
  ser2netweb çalışırken yazılır: ağ geçidinin kendisi yokken de geçerli kalması gereken her şey
  için bir heartbeat register'ı ve PLC'nin kendi watchdog'unu kullanın (rehberin
  [*Modbus ve MQTT*](kilavuz/modbus-mqtt.md) sayfasında *MQTT komutları*).
- `min`, `max`, `allowed` ve `pulse_ms` yalnızca MQTT için geçerlidir, Modbus/TCP master'ları
  için değil.
- String'ler ve register bitleri salt okunurdur; bir yazma tek bir noktaya gider (FC5, FC6 ya
  da FC16), asla bir aralığa değil.
- Kimin yazabileceğine broker karar verir: `<topic>/+/set`, `<topic>/tx` ve düğümün NCMD /
  DCMD topic'lerine yalnızca güvenilir istemcilerin yayımlamasına izin verin, TLS ve bir
  kullanıcı adı kullanın (pano MQTT'den yazma alan bir eşlemeyi **CMD** ile işaretler).
- Bir 2.8 düğümü (onun yaptığı bir küme düzenlemesi) ya da 2.8'e dönmek `word_order`, `bit`,
  `length`, `min`, `max`, `allowed`, `poll` anahtarlarını, blok okumaları, birim yönlendirmeyi,
  JSON değerlerini, unit durumlarını ve MQTT TLS dosyalarını atar; 2.8 yeni tipleri okuyamaz.
- Bir 3.0 düğümü (onun yaptığı bir küme düzenlemesi bunları korur; kendi eşlemelerinde
  olamazlar) ya da 3.0'a dönmek `mqtt.protocol`, `clean_start`, `session_expiry_s`,
  `message_expiry_s` ile noktaların `pulse_ms`, `safe_value` ve `safe_after_s` anahtarlarını
  atar: eşleme o zaman MQTT 3.1.1 konuşur, darbeli bir coil true yazılınca açık kalır ve
  hiçbir güvenli değer yazılmaz.
- 3.12 sürümündeki bir düğüm (ondan yapılan bir küme düzenlemesi bunları korur) ya da 3.12'ye
  dönmek `mqtt.ha_discovery`, `ha_prefix` ile noktaların `unit_of_measurement`, `device_class` ve
  `state_class` anahtarlarını düşürür; Home Assistant'ın aldıkları broker'da kalır, bu yüzden
  önce keşfi kapatın.
