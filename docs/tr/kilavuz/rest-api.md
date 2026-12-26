---
title: "REST API: /api/v1, token'lar, OpenAPI"
description: "Otomasyon için /api/v1'deki JSON REST API: bearer token'lar, eşlemeler, canlı değişiklikler, trafik geçmişi, konsol dizileri, önyükleyici işleri, OpenAPI."
---

**🌐 [Türkçe](rest-api.md) · [English](../../user-guide/rest-api.md)**

# REST API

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
[Güncellemeler](updates.md)) için de bu geçerlidir: böyle bir güncellemeden sonra anahtara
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
[Değişiklik geçmişi](change-history.md)): `GET /config/versions` (`?mapping=<id>` /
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
`.../ids`, `.../frames?after=SEQ&limit=N` (halka tampon; sonraki
istek yanıttaki `next` ile yapılır: baştan başlayan bir hat çerçevelerini yeniden 1'den
numaralar, son çerçeveyi aşan bir `SEQ` o zaman tamponu başından verir ve `last_seq` bu
`SEQ`'dan küçük olur; öncekinden farklı bir `since`, hattın baştan başladığını söyler), `POST .../send` (bir çerçeve ya da
bir liste, `{"id": "123", "data": "0102"}`; her çerçevenin sonucu, yankısı geldiğinde, en çok
bir saniye ya da `?wait=` ile 0–30 saniye içinde; yanıttaki `batch` gönderimin adıdır, `done`
her çerçevenin sonucunun belli olup olmadığını söyler; API 1.13.0, `can-send-batch` özelliği), `GET .../send/{batch}` (her çerçeveye
ne olduğu: `state` `running` ya da `done`, `summary`, gönderim sırasıyla `results`; yalnızca
özet için `?results=false`, önce gönderimin bitmesini 30 saniyeye kadar beklemek için
`?wait=`), `DELETE .../send/{batch}` (henüz kuyrukta bekleyen çerçevelerini bırakır: `failed`,
hata `cancelled`; adaptöre geçmiş olanlar geri alınamaz), `GET/POST .../periodic`,
`DELETE .../periodic/{job}`,
`PUT .../settings` (bit zamanlaması ve modlar hemen: hattın canlı bir değişikliği),
`POST .../flush`, `POST .../busrestart`, `POST/DELETE .../lock`. Canlı trafik
`/api/v1/can/buses/{id}/stream` adresinde bir WebSocket'tir (alt protokol `ser2netweb.can.v1`); aynı token ya da web arayüzündeki oturumla açılır. Bir
hattın USB adaptörünü ödünç verme (özel mod): `GET/POST/DELETE /can/buses/{id}/lend`
(`features` içinde `can-lend`); CAN rehberi: [`docs/tr/CAN.md`](../CAN.md).
Bir gönderimin `batch`'ini onu gönderen token ya da hesap ve yöneticiler görür (diğerleri 404
alır); gönderim bittikten sonra 10 dakika, hat başına en çok 64 tanesi (önce en eski biten
gider) ve bir gönderenin hat başına en çok 16 süren gönderimi yalnızca bellekte saklanır (bunun
ötesinde yeni bir gönderim eskisi gibi çalışır, `batch`'i `null` olur). Bir gönderim, her
çerçevenin sonucu belli olunca, hattı durunca, yeniden başlatılınca ya da silinince veya en
uzun `max_age_ms`'inden 2 s sonra biter: o anda son sonucu belli olmayan bir çerçeve — hâlâ
kuyrukta bekleyen ya da adaptöre geçmiş (yine de gitmiş olabilecek) bir çerçeve — `failed`,
hata `session-closed` olur. Bekleme sunucunun olay
döngüsünde (event loop) yürür ve iş parçacığı (thread) tutmaz. Bir çerçevenin 600000'i
(10 dakika) aşan `max_age_ms`'i 600000 sayılır. Hattın tek gönderen için grup gönderiminde her
`POST …/send` ayrı bir gönderendir ([CAN](../CAN.md)): grubu ve sırayı korumak için sonraki
parçayı öncekisi bitince gönderin (`GET …/send/{batch}?wait=`) ya da `tx.session_queue`'yu
büyütüp tek ve daha büyük bir liste gönderin.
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
ARXML, KCD ya da SYM dosyası, en çok 16 MB, admin token'ı; çalışan hat dosyayı okuyunca yanıt
verir, ama en çok 10 saniye bekler: o sürede okunmayan dosya şimdilik `"loaded": false`
görünür; yüklemeden, bağlamadan ya da hat başladıktan hemen sonra veritabanlarını isteyen
çağrılar onlar okunana kadar en çok 10 saniye bekler: veritabanı listesi, `GET .../signals`,
`.../signals/messages`, `.../signals/decode`, `.../signals/send`, `GET .../restbus` ile
`start`, `values` ve `send`, sinyal tetikleyicili bir yakalama ya da zaman çizelgesi;
simülasyonun `stop` ve `reset` çağrıları ile `.../signals/history` hiç beklemez), `DELETE
.../databases/{ad}` (dosyayı ayırır ve sürmekte olan bir okuma bitince siler: en çok 10
saniye, başka bir program dosyayı açık tutuyorsa 2 saniye daha bekler; hattın varsayılanı
onu bağlıyorsa ya da hat onu bu arada yeniden bağladıysa dosya kalır, `"kept": true`;
silinemeyen bir dosya yine de ayrılır ve yanıt `500` `save_failed` olur), `GET
.../signals` (çözülen değerler), `.../signals/history`,
`.../signals/decode?id=123&data=0102`, `POST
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
geri gönderilen parola kayıtlı olanı korur (`null` siler);
adaptörün python-can `args` değerleri arasındaki bir token ya da parola da maskelenir ve maskeli
geri gönderilince korunur. Web arayüzünün kendi uç
noktaları (`/api/status`: panonun tablosu; `X-Content-Hash`'ini geri gönderen sayfaya `204`
ya da yalnızca değişen sayaçlarla yanıt verir) tarayıcı içindir: script'ler `/api/v1`
kullanır.

**Canlı ve varsayılan ayarlar** (`features` içinde `live-settings`, API 1.7.0): API'den
yapılan bir değişiklik, web arayüzündeki gibi canlıdır
([Canlı ve varsayılan ayarlar](live-settings.md)): yanıtında `"saved": false`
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
alanı varsayılanına döndürür (`{"network":{"allowed_client_ips":null}}`). Bir `POST` ya da
`PUT`'ta `null` ayarı boş bırakır; bir sayı, koruyan bir anahtar (`mqtt.tls_check_hostname`),
`serial.exclusive` ve `network.tcp_keepalive` o zaman varsayılanını alır. Sonuç her düzenleme
gibi denetlenir; reddedilen bir patch hiçbir şeyi değiştirmez (HTTP 400). Bir değişiklik
varsayılan olarak kaydedilene kadar canlıdır (yukarıda); varsayılan olarak kaydetme önceki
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
adlandırılır. 64 düzeyden derin iç içe geçmiş bir JSON gövdesini (`invalid_json`) ve herhangi
bir yerinde, bir anahtarda bile, eşi olmayan bir surrogate kaçışı bulunan gövdeyi (`validation`:
bir emojinin ortasından kesilmiş metin, ikinci yarısı olmayan `"\ud83d"`; saklanamaz) her çağrı
hiçbir şeyi değiştirmeden `400` ile reddeder (`POST /import` böyle bir anahtarı `warnings`
içinde adlandırıp yok sayar). Beklenmeyen bir sunucu hatası da JSON bir `500`
döner. Bilinmeyen bir yol
`404` (`not_found`), yolun desteklemediği bir metot `405` (`method_not_allowed`;
desteklenenler `Allow`'da) JSON yanıtını alır.
Bir eşlemenin içerik kuralları `options.content_rules`'tır (`{"name", "match", "pattern",
"direction", "min_interval_s", "enabled", "disabled_reason"}` listesi; API özelliği
`content-alerts`; hiç yoksa
yanıtta yer almaz): kullanılamayan bir kural `400` ve nedeniyle reddedilir (`Content rule 1:
one search of a test text took longer than 1 s on this machine ...`),
düzenli ifadesi uzun sürebilecek
bir kural bir `warnings` girdisiyle kabul edilir; bkz.
[Trafik içeriği uyarıları](content-alerts.md).
Kaydedilemeyen bir değişiklik hiçbir şeyi değiştirmez: yapılandırma doğrulanmıyorsa — örneğin
etkin başka bir eşlemeyle aynı seri portu, MQTT client ID'sini, Sparkplug B edge node'unu ya
da komut topic'ini kullanacak bir başlatmada — `400` (`validation`),
`config.json` yazılamıyorsa (dolu ya da salt okunur disk) `500` (`save_failed`) döner.
(Değişiklik artık canlı olduğundan onu yalnızca varsayılan olarak kaydetme ve port havuzları
ya da önyükleyiciler getiren bir içe aktarma yazar.)
Durdurma her zaman durdurur.

**Tek değişiklikte çok sayıda eşleme:** `POST /import`, **Ayarlar → Eşlemeleri dışa / içe aktar**'ın
yazdığını ya da `GET /mappings`'in döndürdüğünü (`{"mappings": [...]}`), bütün bir
`config.json`'u (yalnızca eşlemeleri kullanılır) ya da klasik bir `ser2net.yaml` /
`ser2net.conf`'u alır. `?mode=merge` (varsayılan) aynı id'li, yoksa aynı adlı eşlemeyi
günceller (güncellenen bir eşleme gövdede olmayan ayarlarını, gövdede `********` maskesi olan
yerde de kayıtlı parolasını korur; eklenen eşlemede o parola boş kalır), diğerlerini ekler;
`?mode=replace` mevcut eşlemelerin hepsini gövdedekilerle
değiştirir. Tek bir kayıttır — tek yedek, ya hep ya hiç: geçerli olmayan bir sonuç (aynı portta
iki eşleme gibi) bütünüyle reddedilir (HTTP 400) ve hiçbir şey değişmez. Bir dışa aktarmanın ya
da `config.json`'un CAN hatları (`can_buses`) aynı şekilde, yalnızca yönetici token'ıyla içe
aktarılır (başka bir token'ın içe aktarması onları bir uyarıyla dışarıda bırakır); onları
içermeyen bir gövde CAN hatlarını olduğu gibi bırakır. Gövdedeki eşlemelerin önyükleyicileri
de öyle (3.9.0, özellik `import-bootloader`: bir dışa aktarmanın ya da `config.json`'un
`bootenv`'i, içe aktarma formunun aldığı gibi alınır — bkz. [Yapılandırma & durum
dosyaları](configuration.md) içinde *Önyükleyiciler eşlemeleriyle birlikte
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
`/updates/approve`'a ulaşır ([*Filo güncellemeleri*](fleet-updates.md#filo-güncellemeleri), *Otomatik ve filo güncellemeleri* sayfasında); diğer her yol
onları reddeder. `scoped_api_tokens`'ta tutulurlar; 3.5.0 öncesi bir sürüm bu anahtarı atar:
orada çalışmaz olurlar. İki kapsam daha (3.6.0): **Geçmiş: okuma** (History: read)
yalnızca trafik geçmişinin okuma çağrılarına (aşağıda), `GET /api/v1/info`'ya ve 3.13.0'dan
beri [MCP uç noktasının](ai-assistants.md) okuma araçlarına ulaşır;
**Önyükleyici: uygula** (`bootenv-apply`) yalnızca [önyükleyici ortamı](bootloader.md)
çağrılarına (`/api/v1/bootenv/...`, `/api/v1/mappings/<id>/bootenv...`) ulaşır ve orada her
modda bir yöneticinin yaptığı gibi uygular. 3.6.0 öncesi bir sürüm yalnızca bunlara sahip
bir token'ı yok sayar (orada çalışmaz olur; aşağıya bakın).

**Tek token'da birden çok kapsam** (3.6.0): **Kapsamlar (aşağıda işaretle)** rolü,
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

**Trafik geçmişi** ([Trafik geçmişi](traffic-history.md); API 1.10.0, özellik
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
asc, trc, blf, raw, sessions-csv ya da sessions-json; aynı süzgeçler (oturum
listesinde `from`, `to` ve `session`; diğerleri dikkate alınmaz), `gzip=1`, `utc=1`,
`content=hex|text|both` (text) ve `modbus=1` ile dosyayı akış olarak verir (`api_history_export`
olarak denetim kaydına yazılır; `HEAD` yalnızca başlıkları verir ve denetim kaydına yazılmaz;
500 000 kayıttan fazla bir BLF için `400`, python-can yoksa BLF için `501`, ona yer yoksa
`507`). `from` ve `to` 1 ile 9999 yılları arasında bir zamandır (yoksa `400`) ya da
(3.13.0, özellik `history-marks`) `mark:<id>`, o id'li en yeni işaret, ya da `no:<kayıt numarası>`; böyle
bir şey yoksa `404` `no_mark`. `POST /history/{key}/marks` `{"text": "812 başlıyor", "id":
"run-812-start"}` (`id` verilmeyebilir; operatör ya da admin token'ı) o âna bir
[işaret](traffic-history.md#işaretler) koyar ve yazılınca `201` ile `no`, `time` (ns), `text`, `id` ve `user`
alanlarını verir; hattın geçmişi kayıt yapmıyorsa `409` `off`, hatta dakikada 60'ı geçince `429`,
yazılamadıysa `503`. `GET /history/{key}/marks?from&to&cursor&limit` onları en yeniden başlayarak
listeler. Okuyan her çağrı,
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

**Arşiv hedefleri** ([Arşiv hedefleri](archives.md); API 1.10.0, özellik
`history-archive`). Bir hedef geçmişi host'un dışına gönderir ve kimlik bilgileri tutar; bu
yüzden **hiçbir token bir hedefi değiştirmez, sınamaz ya da çalıştırmaz** (bir adminin kendi
erişim token'ı da): aşağıdaki üç `GET` dışındaki her çağrı her token'a `403` verir; bunları
bir admin web arayüzünde yapar, onun sayfası aynı çağrıları `/api/history/archive/...`
altında yapar (bir adminin oturumu, `X-CSRF-Token` başlığı) ve denetim kaydına yazılır.
`GET`'ler bir admin token'ı alır (admin rollü REST API token'ı, bir adminin kendi erişim
token'ı; operatör, viewer ve kapsamlı token'lar `403` alır): `GET /history/archive` hedefleri `status`'larıyla (`state`: idle, uploading, ok,
waiting (hâlâ yazılan segmentler dışında her şeyi almış bir ham arşiv: bir sorun yok),
partial (bazı hatlar başarısız: `line_errors` her birini nedeniyle verir),
failing, host-key, unavailable, off; `last_ok`, `error`, `failures`, `next_try`, `next_due`,
`files`, `bytes`, `missed` ve `missed_acknowledged` (gönderilmeden silinen kayıtlar ve
onlardan bir adminin onayladıkları), `last_file`, hat başına `unsent`, `waiting` (kalanı
yazılmakta olan segmentte bulunan hatlar), `behind`, `lines`: her hatta
kaldığı yer `no` (son aldığı kayıt) ve dosya numarası `seq`, `backup_at`: son yapılandırma
yedeğinin gittiği zaman (Unix zamanı; yoksa `null`)), hangi türlerin olduğunu (ve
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
geçmiş](traffic-history.md#diğer-düğümler-ve-tüm-geçmiş)): `GET /history/overview` her düğümü listeler
(`node`: bu düğümün ve bir cluster düğümünün düğüm kimliği, *Filo güncellemeleri*'ndeki uzak bir
düğüm için `fleet:<id>`, elle eklenmiş ve henüz hiç yanıt vermemiş bir cluster düğümü için
`""`; `name`, `kind` `self` / `peer` / `remote`, `status` `ok` / `old` /
`unreachable` / `forbidden` / `busy` / `error`, `detail`; diğer düğümlerin `addr`, `url`, `version` ve
`detail`'i yalnızca bir adminin token'ı için, diğerlerine boş) ve onun `lines`'ını (`GET
/history` gibi, artı `archived`: bir arşiv hedefine son yükleme, epoch saniye, ya da `null`);
`?nodes=local` yalnızca bu düğüm. `GET /history/search?address&user&kind&from&to&line&limit&nodes`
her düğümün hatlarının oturumlarında arar (yalnızca üst veri, en yeniden başlayarak; `nodes`:
`all`, `local` ya da düğüm kimlikleri; `truncated`: `limit`'ten (en çok 1000) fazlası
eşleşti; `complete: false` (en üstte ve o düğümün `nodes` girdisinde): bir düğümün araması 3
saniyelik süresinde durdu ya da orada çalışmadı — `status` `busy` (şimdi ona yer yok),
`error` (yanıt yok) ya da `unreachable` (düğüm kapalı ya da `nodes`'taki bir kimlik şu anda
hiçbir düğümün değil); kullanıcı başına aynı anda bir arama). `GET /history/nodes/{node}`,
`/history/nodes/{node}/{key}` ve onun `/sessions`, `/events`, `/export`, `/verify` çağrıları,
başka bir düğümün hattı için bu düğüm üzerinden yukarıdaki çağrılardır: token'ın rolü burada
da geçerlidir (viewer token trafik almaz), o düğümün kuralları da orada. 3.6.0 öncesi bir
düğüm `501` `old_node` ("history needs 3.6 on <node>"), yanıt vermeyen bir düğüm `502`,
token'ında orada Geçmiş: okuma olmayan uzak bir düğüm `403`, bu düğümün alabileceğinden büyük
başka bir düğüm yanıtı `413` (daha az kayıt isteyin), veri diskinde
bir indirme için yer olmayan bir düğüm `507` yanıtını verir. Bu düğüm üzerinden aynı
anda toplam 8'den ya da bir kullanıcı veya token için 3'ten fazla indirme ve zincir denetimi
(`/verify`) `429` alır; cluster düğümlerinin hatlarından birkaç saniye içinde yer bulamayan
okumalar da (`/sessions`, `/events`): aynı anda kullanıcı ya da token başına 2, cluster
düğümlerine geçmişleri için giden tüm istekler için 6. Bir zincir denetimi orada ne kadar
sürerse o kadar sürer, birkaç GB'lık bir hatta dakikalarca; eski sürümlü bir düğüm zamanında
yanıt vermeyebilir (`502` `timeout`): denetimi orada sürer, sonucu hattın `chain`'inde bulunur.
`/export`'un bir `HEAD`'i orada bir `HEAD`'dir: başlıklar, hiçbir şey üretilmez, denetim kaydına
yazılmaz. Başka bir düğümün hatasının `detail`'i bir adminin token'ı için o düğümün kendi
metni, diğerleri için sade bir metindir ("<node> does not answer").

**Bir eşlemenin seri hattı** (3.13.0; viewer token'ı yalnızca okur): `GET
/api/v1/mappings/<id>/lines` (özellik `lines`) `dtr` ve `rts`'yi (`true`: etkin; `null`: port
kapalı ya da böyle bir hattı yok), `open`'ı ve eşlemenin eylemlerinin adlarını (`actions`;
`options.line_actions`: `name`, `steps`, `confirm`; [adımlar](console.md#dtr-rts-ve-sıfırlama-desenleri))
yanıtlar. `POST` şunlardan birini alır: `{"dtr": true, "rts": false}` (biri ya da ikisi),
`{"pulse": "dtr", "ms": 100}` (hat o süre boyunca öbür durumda, sonra eski hâlinde), `{"action":
"ESP32 reset"}` ya da `{"steps": "dtr off, rts on, 100 ms, rts off"}`; her birinin yanında
`"capture_s"` (0 ile 30) verilebilir: yanıt o kadar sonra gelir ve `captured`, ilk değişiklikten
itibaren cihazın gönderdiklerini `text`, `hex` ve `base64` olarak taşır (en çok 64 KB; `dropped`:
fazlası kaç bayt). Reddedilirse: 409 `unsupported` (`reason` aşağıdaki gibi), `busy` (`job`),
`port` (açık değil), `no_lines`, `in_use` (hattı akış denetimi ya da RS-485 sürüyor), `rfc2217`
(bağlı bir RFC 2217 istemcisi hatları ayarlıyor); 404 `no_action`; 429 `limit` (zaten 32 çağrı
cihaz bekliyor).
```bash
# bir kartı sıfırla ve sonraki 5 saniyede yazdıklarını oku
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"action":"ESP32 reset","capture_s":5}' http://HOST:8080/api/v1/mappings/<id>/lines
```

`POST /api/v1/mappings/<id>/break` (özellik `break`) bir seri BREAK gönderir: gövdesiz çağrı
eşlemenin süresinde (`options.break_ms`), `{"ms": 500}` o kadar uzun (50 ile 3000 arası) bir
BREAK; yanıt `{"sent": true, "ms": 500}` olur. `{"sysrq": "s"}` bir BREAK ve o Linux SysRq
tuşunu gönderir (küçük bir harf ya da rakam; `b` ya da `c` için kimse sormaz) ve ikisi de gidince
`job` ile yanıtlar (10 saniyeden uzun sürerse 202 ile).
`{"repeat_for_s": 30}` (1 ile 60) o süre boyunca her saniye bir tane gönderir ve 202 ile `job`'u yanıtlar; `POST /console/jobs/<iş id>/stop` onu bitirir. Reddedilirse: 409
`unsupported`, `busy`, `port` (açık değil, gönderemiyor ya da o sırada kapandı),
`stopped` (SysRq işi durduruldu), 429 `limit` ([BREAK ve
SysRq](console.md#break-ve-sysrq)).

**Bir soru, bir yanıt** (3.13.0, özellik `exchange`; operatör ya da admin token'ı): `POST
/api/v1/mappings/<id>/exchange` cihaza bayt gönderir ve gelenlerle yanıt verir. Gönderilecek şey
`text` (eşlemenin konsol kodlamasıyla, ardından `eol`: `lf`, `crlf` ya da `none` verilmedikçe
`cr`), `hex` ya da `base64` olur (en çok 64 KB; bunlarda `eol` yalnızca verilirse eklenir). Yanıtı
neyin bitireceğini `until` söyler, hangisi önce gelirse: `gap_ms` (cihaz son baytından sonra bu kadar
sustu; 1 ile 10000; `until` verilmezse `{"gap_ms": 100}`), `delimiter` (bu baytlar, `\r \n \t
\xHH` ile; yanıta dâhildir), `length` (bayt) ya da `regex`. `timeout_s` (5; en çok 60) ve
`max_bytes` (en çok 65536) her durumda sınırdır.
```bash
P=http://HOST:8080/api/v1/mappings; H="Authorization: Bearer $TOKEN"
# teraziyi oku: yanıt CR LF ile biter
curl -H "$H" -d '{"text":"W","until":{"delimiter":"\r\n"}}' $P/<terazi>/exchange
# {"reply":{"hex":"20 20 31 …","base64":"ICAxMi…","text":"  12.40 kg\r\n"},"bytes":12,"ended":"delimiter","ms":38,"more":0}
# projektörü aç (RS-232 komutları üreticiye göre değişir: kılavuzuna bakın)
curl -H "$H" -d '{"text":"PWR ON","until":{"regex":"OK|ERR"},"timeout_s":10}' $P/<projektör>/exchange
# UPS'e durum satırını sor
curl -H "$H" -d '{"text":"Q1","until":{"delimiter":"\r"},"timeout_s":2}' $P/<ups>/exchange
```
Yanıt `200`'dür: `reply` (`text`, `hex`, `base64`), `bytes`, `ended` (`delimiter`, `length`, `regex`,
`gap`, `max` ya da `timeout`: başladı ama süresinde bitmedi), `ms` ve `more`: bitişin hemen
ardından gelen, yanıtta olmayan bayt sayısı. `504` `no_reply`: cihaz hiçbir şey göndermedi. `409`
`unsupported` (`reason` aşağıdaki gibi; Modbus gateway'de çalışmaz), `busy` (`job`: portu bir dizi
ya da aktarım tutuyor) ya da `port` (açık değil, beklerken gitti ya da baytlar porta
verildi ama port göndermiyor, örneğin akış denetimi yüzünden; sonradan gidebilirler); `422`
`regex`: düzenli ifade gelen yanıtta çok yavaş kaldı; `429` `limit`. Bir hatadaki `"sent": true`,
baytların cihaza gittiğini söyler. Bilinmesi
gerekenler:

- Çağrı beklerken portu tek başına tutar: o sırada diğer istemcilerin ve konsolların gönderdikleri,
  bir dizide olduğu gibi, atılır. Sık soran bir betik konsol kullanan birini engeller.
- Aynı eşlemedeki çağrılar sırayla çalışır ve süren bir sıfırlama deseninin ya da BREAK'in
  bitmesini bekler; her biri en çok `timeout_s` kadar (sonra `409` `busy`).
- Yanıt, baytlar porta verildiği anda başlar: yankı yapan bir cihaz soruyu, kendiliğinden yazan bir
  cihaz da kendi metnini yanıta katar.
- Yaklaşık 20'nin altındaki bir `gap_ms`, USB adaptörlerinde ve Windows'ta güvenilir değildir.
- İş saklanmaz. Hattın geçmişinde token'ın adıyla bir oturum, denetim kaydında token ve eşleme
  başına en çok 10 dakikada bir, sayısıyla birlikte bir `api_exchange` kaydı olur.

**Konsol komutları, diziler ve dosya aktarımları** (API 1.10.0, özellik `console-sequences`;
[kullanıcı tarafı](console.md)): operator ya da admin token'ı gerekir (viewer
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
(`job`: portu tutan işin kimliği), 400 `validation` (`path`: yanlış olan kısım) ya da
toplu çalıştırmada `invalid` (`rows`), 429 `limit`.
```bash
# kayıtlı bir diziyi değerleriyle çalıştır, sonucu 60 sn'ye kadar bekle
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<öğe kimliği>","mapping":"<kimlik>","params":{"ipaddr":"10.0.0.7"}}' \
  "http://HOST:8080/api/v1/console/run?wait=60"
# aynısını iki kartta birden, her birini kendi adresiyle
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"item":"<öğe kimliği>","csv":"mapping,ipaddr\nkart-1,10.0.0.11\nkart-2,10.0.0.12"}' \
  http://HOST:8080/api/v1/console/run
# YMODEM ile dosya gönder (önce cihazda loady'yi başlatın), sonra izle
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
  --data-binary @u-boot.itb \
  "http://HOST:8080/api/v1/console/transfers?mapping=<kimlik>&protocol=ymodem&name=u-boot.itb"
curl -H "Authorization: Bearer $TOKEN" "http://HOST:8080/api/v1/console/transfers/<iş kimliği>?wait=30"
```
`POST /console/transfers` `protocol` olarak `xmodem`, `xmodem-1k` ya da `ymodem` ve gövde
olarak dosyayı (ya da `file` parçalı bir multipart form: YMODEM için birden çok) alır, en
fazla 64 MB; `POST /console/transfers/<iş kimliği>/cancel` onu iptal eder.

**Önyükleyici ortamı** (API 1.10.0, özellik `bootloader-env` — bir **önizleme**: `GET
/info` onu `"preview"` altında da listeler; [kullanıcı tarafı](bootloader.md)): operatör ya da yönetici token'ları veya
`bootenv-apply` kapsamlı bir token. Profiller: `GET/POST /bootenv/profiles`,
`GET/PUT/DELETE /bootenv/profiles/<ad>` (gizli alanlar REDACTED; REDACTED gönderen bir `PUT`
onları korur; `POST`'ta `"text"` ya da `"from_snapshot"`; yöneticiler). Bir kart: `GET
/mappings/<id>/bootenv` (ya da `POST .../bootenv/pull`) onu bir anlık görüntüye okur,
`GET/PUT/DELETE /mappings/<id>/bootenv/<ad>` (ya da `.../bootenv/vars/<ad>`; `apply`, `factory`, `pull`,
`default`, `vars`, `dirty` ve `power-on` adlarına ve içinde `/` olan adlara yalnızca böyle
erişilir; katı bir ad
olmayan ad 400 alır; sayfalar `POST .../vars/<ad>/read` ile okur) tek bir değişken,
`POST /mappings/<id>/bootenv/apply` bir profil (`{"profile", "values", "mode":
merge | exact | factory, "method": auto | A | B | C, "verify": "reboot", "save": false,
"reset": true | false, "reset_first": true, "ack_unsaved": true, "new_board": true
(yöneticiler), "force": true, "ram_addr", "expect": {"serial#": ...}}`; bir sıfırlama
eşlemenin kart ayarlarında ayarlanmış birini ister ve bilinmeyen bir `saveenv`'den sonra
`ack_unsaved` olmadan yapılmaz), bir metin —
`file` ve aynı alanlarla multipart bir form, alanları sorguda olan bir `text/plain` gövde
ya da JSON'da `"text"` — parametresiz, tam olarak olduğu gibi yazılır (`"profile"` bu durumda yalnızca profile ait
seçenekleri — yöntem, korunan değişkenler, … — kullanılan profili adlandırır, `"save_as_profile"` onu saklar; dosya UTF-8'dir) — ya da ikisi de yoksa
eşlemenin varsayılan ortamı (bu durumda başka bir şey taşıyan istek — yanlış yazılmış bir alan,
`values`, varsayılan ortamınkinden başka bir `mode` — 400 ile reddedilir, hiçbir şey yazılmaz); `POST .../bootenv/factory` bir fabrika sıfırlaması.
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
# hazırlık: bootenv-apply kapsamlı bir token ile bir metni tam modda uygula
curl -X POST -H "Authorization: Bearer $TOKEN" -F file=@env.txt -F mode=exact \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
# kayıtlı bir profili bu kartın parametre değerleriyle uygula
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"profile": "factory", "values": {"serial": "A1234"}}' \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
# bir kartı varsayılan ortamına döndür (operatör token'ı)
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://HOST:8080/api/v1/mappings/<id>/bootenv/apply?wait=60"
```

## Asistan token'ları

Asistan token'ı (3.14.0; API 1.15.0, özellikler `assistant-tokens`, `assistants` ve `/mcp`'deki iş
yapan araçlar için `mcp-act`) bir test düzeneği, bir betik ya da bir [yapay zekâ
asistanı](ai-lab.md) içindir: yalnızca adını verdiği hatlara ulaşır, orada da yalnızca haklarının
izin verdiğini yapar. `GET /api/v1/info` ona ikisini de `caller.assistant_token` altında söyler.

**Oluşturma:** web arayüzünde (*Ayarlar → Asistan token'ları*) ya da `/api/v1/assistant-tokens` ile;
bu yol bir admin token'ı ya da bir operatörün veya adminin kişisel erişim token'ını ister. `GET`
listeler, `POST` oluşturur ve token'ı bir kez gösteren bir `201` döner; `GET`, `PATCH` ve `DELETE
/assistant-tokens/<id>` birine bakar, onu değiştirir (`"paused": true` da) ve iptal eder. Alanlar:

- `name`: 1–64 harf, rakam, `.`, `_`, `-`;
- `lines`: `m-<eşleme kimliği>` ve `c-<CAN hattı kimliği>` listesi ya da sonradan eklenenler de içinde
  bütün hatlar için `"*"`;
- `rights`: `read`, `send`, `control` (DTR / RTS, BREAK), `run` (kayıtlı komutlar ve diziler) ve
  `restart`; her biri `free`, `ask` (her işleme önce bir insan izin verir) ya da `no`; `read` hiçbir
  zaman `ask` olmaz, diğerlerinin hepsi onu gerektirir. `control` hakkı `ask` ise DTR / RTS'yi
  değiştiren ya da BREAK gönderen kayıtlı bir dizi de sorar;
- `expires_days` (30; `0`: hiçbir zaman) ve `act_hours` (`0`: sınırsız); bu süreden sonra yalnızca
  okur. Başka bir token'la oluşturulan ya da uzatılan, ondan geç bitmez;
- `account`: hiçbir hesaba ait olmayan bir token için `false` (adminler).

REST API ile oluşturulan, onu oluşturan token'la birlikte gider: kişisel bir erişim token'ı, adlı bir
token ya da ana token (`made_with` onun adıdır, ana token için `api-token`). O iptal edilince,
değiştirilince ya da süresi dolunca oluşturduğu asistan token'ları da iptal edilir; o çalışmazken
onlar da çalışmaz. `assistant_token_idle_days` gündür oturum açmamış bir LDAP ya da SSO hesabının
erişim token'ı asistan token'ı oluşturamaz; hatlarını, haklarını ve bitişlerini de değiştiremez:
`403` `resting`.

Bir `PATCH` ya bütünüyle yapılır ya da hiç yapılmaz; token'ın o an yaptığını da bitirir. Tek bir token
hakkındaki yanıtlarda `ETag` bulunur. `PATCH` ya da `DELETE` ile `If-Match` olarak geri gönderilirse
çağrı yalnızca token'ın hatları, hakları ve bitişleri hâlâ aynıysa geçer; yoksa hiçbir şey değişmez ve
yanıt `412` `precondition_failed` olur. Duraklatma `ETag`'i değiştirmez.

```bash
# bir test düzeneği için token: tek kart, sıfırlaması ve kayıtlı diziler, bir yıllığına
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"rig-1","lines":["m-<kimlik>"],"rights":{"read":"free","control":"free","run":"free"},
       "expires_days":365,"account":false}' http://HOST:8080/api/v1/assistant-tokens
```

**Ulaştıkları;** yalnızca kendi hatlarında, başka hiçbir yerde:

| Hak | Çağrılar |
|---|---|
| `read` | `GET /mappings/<id>` ve `/lines`; `GET /can/buses/<id>` ile `/status`, `/ids`, `/frames`, `/diagnosis` ve `/signals`; `GET /history/<hat>` ile `/sessions`, `/events`, `/export`, `/verify` ve `/marks` |
| `send` | `POST /mappings/<id>/exchange`; `POST /can/buses/<id>/send`, o işin `GET` ve `DELETE`'i |
| `control` | `POST /mappings/<id>/lines` ve `/break` |
| `run` | kayıtlı bir `item` ile tek bir `mapping`'de `POST /console/run`; kendi başlattığı işler: `GET /console/jobs/<iş kimliği>`, `/transcript`, `POST …/stop` |
| `restart` | `POST /mappings/<id>/restart`, `POST /can/buses/<id>/restart` |
| `read` dışında herhangi biri | `POST` ve `DELETE /assistants/reservations/<hat>` |

Geri kalan her şey `403` alır: eşleme listeleri, ayarlar, WebSocket'ler ve var olsun olmasın
başkalarının hatları.

**Bir işlem o anda yapılamıyorsa** yanıtta `error`, `detail` ve biliniyorsa `holder` ile `retry_s`
(`Retry-After` olarak da) bulunur: `403` ile `paused`, `act_ended`, `denied` ya da `revoked`;
`409` ile `taken_over`, `reserved`, `kept_off`, `in_use`, `changed`, `waiting` ya da `unfinished`
([istemde yarım bir komut](ai-lab.md#bir-çağrı-yarıda-kalınca) duruyor); `429` ile `limit`; bir insanın
gözden geçiremeyeceği kadar uzun olana `400` ile `too_long`
([her biri ne demek](ai-lab.md#bir-çağrı-reddedilince)). Başladıktan sonra bitirilen bir çağrı da böyle
yanıtlanır; bir şey gönderilmişse yanıtta `"sent": true` bulunur, `retry_s` bulunmaz: yeniden göndermeden
önce cihazın çıktısına bakın. `retry_s` olmadan gelen `in_use`, hatta birinin işinin çalıştığı ya da onu
başka bir şeyin tuttuğu anlamına gelir; `detail` adını verir, onay da çağrıyı geçirmez. `limit`, bir
insanın o hatta hayır demesinden sonra bir dakika, üst üste üçüncüsünden sonra 10 dakika boyunca da
gelir; bir insan bunu daha erken bitirebilir. Birlikte bekleyen isteklere verilen hayırlar tek sayılır,
üstünden bir saat geçen bir hayır artık sayılmaz. Hakkı `ask` olan bir çağrı bir insanı 45 saniyeye kadar
bekler. `waiting`, henüz kimsenin yanıt vermediği anlamına gelir (`left_s`: daha ne kadar yanıt
verilebileceği); aynı çağrı yinelenince beklemeyi sürdürür, istenen de yalnızca bir kez yapılır.

**Ayırma,** diğer asistan token'larını bir hattan uzak tutar: `{"reason": "gece testi", "minutes": 60}`
ile `POST /assistants/reservations/<hat>` (verilmezse 120, en çok 1440); `DELETE` hattı geri verir.
Token'ın o hattaki son çağrısından 10 dakika sonra da biter. Ayırma yoksa yapılan her işlem hattı bir
dakika tutar. Diğer token'ları ayırma bağlamaz. Onlardan biri bir seri cihaza yazdıysa asistan
token'ı bundan 5 saniye sonrasına kadar bekler.

**Onlara göz kulak olmak** operatör ya da admin token'ı ister, hiçbir zaman asistan token'ı olmaz:
`GET /assistants` onay bekleyenleri, hangi hattın kimde olduğunu, son işlemleri ve `asks_paused`
içinde, bir insanın hayır demesinden sonra hangi token'ın hangi hatta bir şey soramayacağını
(`token`, `line`, `line_name`, `until` ve üst üste kaç hayır dendiğini söyleyen `noes`) verir; `POST
/assistants/approvals/<id>` `{"answer": "once"}`, `"15min"` ya da `"no"` alır, isterseniz isteği
okuduğunuzda onda yazan `right`'ı da: bu arada başka bir yanıt onu kapsamışsa ve `15min` artık başka bir
şeye izin verecekse hiçbir şeye izin verilmez, yanıt `409` `changed` olur. Yanıtlanmış bir istek 10 dakika
boyunca `409` `answered` verir; içinde `answer`, `by`, `at`, `went` (bir şey gönderilip gönderilmediği;
`null`: henüz bilinmiyor) ve `outcome` (sonuç üzerine daha fazlası, İngilizce, örneğin `1344 of 4001 bytes
went out`; bilinen başka bir şey yoksa boş) bulunur. Sonra `404` gelir. `POST /assistants/pause` ve
`/assistants/resume` bütün asistan token'larını durdurur ve yeniden çalıştırır; `DELETE
/assistants/reservations/<hat>` hattı devralır; `PUT /assistants/kept-off/<hat>` `{"hours": 8}` ile (`0`:
yeniden açılana kadar) hattı onlara kapatır, `DELETE` açar ve oradaki bir `asks_paused` süresini de
bitirir.

---

**Sonraki:** [Güvenlik](security.md) · **İlgili:** [Canlı ve varsayılan ayarlar](live-settings.md) · [Konsol komutları ve diziler](console.md) · [Trafik geçmişi](traffic-history.md)
