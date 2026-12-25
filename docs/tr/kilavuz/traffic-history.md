---
title: "Trafik geçmişi: Geçmiş sekmesi, indirmeler, boyutlar"
description: "Her eşleme ve CAN hattı kimin bağlandığının ve neyin gönderildiğinin dairesel, hash zincirli geçmişini tutar: Geçmiş sekmesi, indirmeler, yetkiler, boyutlar."
---

**🌐 [Türkçe](traffic-history.md) · [English](../../user-guide/traffic-history.md)**

# Trafik geçmişi

Her eşleme ve CAN hattı bir trafik geçmişi tutar; bu sayfa Geçmiş sekmesini, indirmeleri, kimin neyi gördüğünü, boyutları, REST API'yi ve komut satırını, diğer düğümleri anlatır.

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
  segmentlerini siler ve bir hat ancak geçmişten silinecek bir şey kalmadığında ya da silmek
  yer açmadığında duraklar (bir boşluk kaydı ne kadarının eksik olduğunu söyler). Bazı dosya
  sistemleri (btrfs, ZFS) silinen bir dosyanın yerini ancak saniyeler sonra gösterir: bu yer o
  arada boş sayılır, böylece gerekenden fazlası silinmez. Bir dakika sonra hâlâ görünmüyorsa
  (dosya sistemi anlık görüntüleri dosyaları tutuyordur) başka segment silinmez, all.log bunu
  yazar ve hatlar diskte daha çok boş yer olunca devam eder; her saat bir segment daha
  denenir.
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

## Geçmiş sekmesi

Panodaki bir eşleme satırında **Geçmiş** (panelin **Trafik geçmişi** sekmesi; eşlemenin
**Günlük** ve **Dosyaya kayıt** sekmelerinin yanında; *Kendi sayfasında aç* `/history/<hat>`
sayfasını verir, oradaki **← Tüm geçmiş** her hattın geçmişine döner) ve bir CAN hattı
sayfasının **Geçmiş** sekmesi (hattın günlüğü sayfanın **Günlük** sekmesindedir):

![Bir Modbus ağ geçidinin Geçmiş sekmesi: Modbus alanları çözülmüş olaylar ve sanal cihaz olarak yeniden oynatma](../../screenshots/tr/08-history.png)

- **Başlık:** sınırının ne kadarının kullanıldığı, kapsam ("son 2 g 6 sa": en eski kaydından
  en yenisine), **Doğrula** ile özet zincirinin durumu, kaydedip kaydetmediği (ya da neden
  kaydetmediği) ve **İndir**. Boyut şimdiye kadarki yazma hızıyla bir saatten azını
  kapsıyorsa (yoğun bir CAN hattı) bir ipucu ne kadarını kapsadığını söyler; adminler için
  boyut formuyla birlikte.
- **Oturumlar:** numara, tür, kim (hesap ya da token), adres, açılış, kapanış, süre, gelen ve
  giden bayt (çerçeve), kapanma nedeni. Tıklamak o oturumun olaylarını gösterir. Liste
  okunabilenlerden hazırlanır: bir segment açılamadığı sürece, onun içinde başlayıp biten bir
  oturum listede yer almaz, yalnızca onun içinde biten bir oturum ise açık görünebilir
  (olaylarda orada bir boşluk görünür, listenin indirilmesi de yarıda kesilir). Oturumlarda ve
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
  gösterilir. Modbus RTU taşıyan başka bir eşlemede **Modbus’ı çöz** işaretlenir (master ağ
  tarafında olmalı: cihaza gidenler istek olarak okunur; seri↔seri köprü çözülmez). Yalnızca
  görüntüdür: geçmiş baytları olduğu gibi tutar.
- **Adminler** sekmede hattın boyutunu da (varsayılan, kendi boyutu ya da kapalı) ve **Bu
  geçmişi sil** düğmesini bulur.
- **Yeniden oynatma:** geçmişin yeniden oynatılması varsa (bir eşleme: *Sanal cihaz olarak
  oynat*; bir CAN hattı: *Trafik geçmişinden oynat*, operatörler), her oturum
  satırında **Yeniden oynat…**, Olaylar görünümünde **Bu aralığı yeniden oynat…** (gösterilen
  olaylar) bulunur ve yeniden oynatmayı doldurur.

## İşaretler

Bir işaret, hattın bir ânına ad verir (3.13.0): *test 12 başlıyor*, *güç kesildi*. Konsolun
üstündeki ve Geçmiş sekmesindeki **İşaretle…** (operatörler; bir eşlemenin ya da CAN hattının
hattında) metni sorar ve işareti o âna koyar. Olaylar görünümü onu adınızla gösterir; yanındaki
**Buradan itibaren göster** ve **buraya kadar** düğmeleri zamanını süzgeçlere yazar, indirme de
bu süzgeçleri kullanır. Bir betik ya da CI işi, REST API ile işaret koyar ve iki işaretin arasında
gelenleri kendi saatine bakmadan alır:

```bash
H="Authorization: Bearer $TOKEN"; URL="http://HOST:8080/api/v1/history/m-<eşleme kimliği>"
curl -X POST -H "$H" -d "{\"text\":\"$RUN başlıyor\",\"id\":\"run-$RUN-start\"}" "$URL/marks"
./run-tests.sh
curl -X POST -H "$H" -d "{\"text\":\"$RUN bitti\",\"id\":\"run-$RUN-end\"}" "$URL/marks"
curl -H "$H" -o "run-$RUN.log" "$URL/export?format=text&from=mark:run-$RUN-start&to=mark:run-$RUN-end"
```

`from` ve `to` alan her çağrıda (olaylar, oturumlar, işaretler, indirmeler, bir eşlemenin yeniden
oynatılması ve `ser2netweb history export --from --to`) `mark:<id>` o id'li en yeni işaretin,
`no:<numara>` o numaralı kaydın yerine geçer. Sınırları:

- İşaret de öbürleri gibi bir kayıttır: özet zincirinde, her indirmede ve arşivlerde yer alır.
  Değiştirilemez ve silinemez; içine kişisel veri yazmayın. İzleyiciler işaretleri görür.
- Metin 1 ile 200 karakter, id 1 ile 64 arası harf, rakam, `.`, `_` ya da `-` olur. Her çalıştırmaya
  ayrı bir id verin: yeniden kullanılan bir id, en yeni işaretini gösterir.
- Bir hatta dakikada en çok 60 işaret konur. Geçmişi kapalı bir hat işaret almaz (`409`); betik
  bunu fark eder.
- Boyut sınırı çevresindeki kayıtları silince işaret de gider. Çağrının 3 saniyede
  arayabildiği kayıtların arasında olmayan bir işaret id'siyle bulunmaz: numarasını kullanın.
- İşaret, hattın bulunduğu düğümde konur; başka bir düğüm üzerinden konmaz.

## İndirmeler

**İndir**, Olaylar görünümünün zaman aralığını ve süzgeçlerini alır (gzip isteğe bağlı):

| Biçim | Ne için |
|---|---|
| Metin (`.log`) | ms, UTC farkı, oturum ve adresiyle iz biçimi: `2026-12-12 19:52:07.123+03:00 #3 10.0.0.5:51234 net>ser [8] 01 03 ...`; oturumlar, hat olayları ve boşluklar kendi satırlarında, Modbus ` \| ` ardından çözülmüş |
| CSV | olay başına bir satır: UTC zaman, epoch ns, kayıt, tür, oturum, oturumun türü, kullanıcısı ve adresi, yön, uzunluk, CAN kimliği (candump'ın yazdığı gibi: `123`, `18FF50E5x`) ve bayrakları (FD, BRS, ESI, RTR, ERR), hex, metin, ayrıntılar. BOM'lu UTF-8: bir hesap tablosu onu UTF-8 olarak okur. `=`, `+`, `-`, `@` (tam genişlikli biçimleri de), sekme ya da CR ile, boşluklardan ya da sıfır genişlikli karakterlerden sonra da, başlayan bir metin hücresinin önüne, hücre içinde de `;` ardından (Türkçe ya da Almanca bölge ayarlı bir hesap tablosu satırı orada böler) `'` konur; böylece hiçbir hesap tablosu bir cihazın ya da istemcinin baytlarını formül olarak çalıştırmaz; hex sütunu baytları tam olarak tutar |
| JSON Lines | her alan, satır başına bir nesne (betikler, bir SIEM); satır ayırıcıları, bidi ve diğer denetim karakterleri metin biçimindeki gibi `\uXXXX` olarak yazılır, her kayıt tek satırdır |
| pcapng | Wireshark: hat için bir arayüz, her veri kaydı için yönü ve ns zaman damgasıyla bir paket, oturum ve hattın olayları paket yorumlarında (son paketten sonrakiler sonda verisiz bir pakette); bir CAN hattı SocketCAN çerçeveleri, bir eşlemenin baytları ham yük (`LINKTYPE_USER0`) olarak |
| candump, ASC, TRC, BLF | can-utils, Vector ve PEAK araçları için bir CAN hattının çerçeveleri (biçimin yorum satırı varsa oturumlar ve olaylar yorum olarak; BLF python-can ister). Bir istemcinin reddedilen, süresi geçen ya da gönderilemeyen çerçevesi metin biçimlerinde, sonucu önündeki yorumda olmak üzere bulunur; yorumu olmayan BLF dosyasına yazılmaz. Bir BLF dosyası ilk baytı gitmeden önce veri diskinde bütün olarak yapılır: en çok 500 000 kayıt (daha fazlası için candump ya da ASC alın) ve disk neredeyse doluyken yapılmaz |
| Ham arşiv (`.zip`) | segmentler ve `manifest.json` saklandığı gibi: `ser2netweb history verify <zip>` çevrimdışı denetler, `ser2netweb history export <zip>` dönüştürür |
| Oturumlar (CSV, JSON) | yalnızca oturum listesi, trafik olmadan (süzgeçlerden zaman aralığı ve oturum uygulanır); oturumların bittiği sırayla (hâlâ açık olanlar sonda) |

Her indirme denetim kaydına yazılır (`history_export`, `api_history_export`: kim, hat,
biçim, aralık, süzgeçler). Sonuna kadar okunamayan bir indirme (hasarlı bir blok, açılamayan
ya da sınırın bu arada sildiği bir segment) yarıda kesilir: tarayıcı ya da istemci eksik bir
indirme bildirir, asla tam bir indirme değil; all.log `broken off` yazar; `ser2netweb
history export` 2 ile çıkar ve başladığı dosyayı siler.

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

## Kim neyi görür

| | izleyici (viewer) | operatör | admin |
|---|---|---|---|
| Oturumlar, hat olayları, boyut, kapsam, zincir durumu | evet | evet | evet |
| Trafiğin kendisi (baytlar, çerçeveler, Modbus alanları) ve içinde arama | – | evet | evet |
| Oturum listesini indirme | evet | evet | evet |
| Trafikle indirme (diğer her biçim, ham arşiv) | – | evet | evet |
| Boyutlar, varsayılan, açık / kapalı | – | – | evet |
| Bir hattın ya da silinmiş bir hattın geçmişini silme | – | – | evet |

Bir izleyicinin Olaylar görünümü hangi yöne ne kadar gittiğini gösterir, neyin gittiğini asla.
(Konsol, izleyiciler için de cihazın son çıktısıyla açılır: onu canlıyken de görürler; cihaza
gönderilen bunun içinde yoktur: [Önceki çıktı](console.md#önceki-çıktı).)
API token'ları rollerine uyar (viewer, operator); **hiçbir token boyut değiştirmez ya da
silmez** (bir adminin token'ı da: bunu bir admin web arayüzünde yapar). **Geçmiş: okuma**
(History: read) kapsamlı bir token (*Ayarlar → REST API token'ı → Diğer token'lar*) her hattın
geçmişini trafiği ve indirmeleri dahil okur, başka hiçbir şeyi okuyamaz (`GET /api/v1/info`
de): bir toplayıcı ya da SIEM için.

## Boyutlar ve ayarlar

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

![Ayarlar → Trafik geçmişi: varsayılan boyut, her hattın boyutu, geçmişlerin diskte kapladığı yer](../../screenshots/tr/09-settings-history.png)

100 MB ne kadar yeter (ölçülmüştür; sıkıştırılabilen veri daha uzun yeter):

| Hattaki trafik | Diskte | 100 MB yaklaşık |
|---|---|---|
| Bir GPS alıcısı: saniyede 2 NMEA cümlesi | 120 B/sn | 10 gün |
| Modbus RTU: saniyede 10 sorgu | 230–300 B/sn | 4–5 gün |
| CAN: saniyede 1000 çerçeve (500 kbit/s'in yaklaşık %35'i) | 3,5 KB/sn | 8 saat |
| 115200 baud, iki yönde yarı yüklü, sıkıştırılamayan veri | 12 KB/sn | 2 saat |
| Kimsenin kullanmadığı bir hat | yalnızca oturumlar ve olaylar | aylar |

Yükseltmeden sonra bir admin panoda bir kez bir bildirim görür: geçmiş kaydı açık ve
boyutları bu düğümün diskinde ne kadar yer ayırıyor; *Ayarlar → Trafik geçmişi* bağlantısıyla.

## REST API ve komut satırı

`/api/v1/history` (API 1.10.0, özellik `traffic-history`): hatlar; `.../<hat>/sessions`,
`.../events` (süzgeçler `from`, `to`, `session`, `dir`, `type`, `q`, `qhex`, `can_id`,
`can_mask`, `cursor`, `limit`, `order` ve `text=1`, `modbus=1`), `.../export?format=...`,
`.../verify`, `.../marks` ([İşaretler](#işaretler)). Zamanlar RFC 3339 ya da epoch ns'dir; bir
işaret ya da kayıt numarası da olur. Ayrıntılar: [REST API](rest-api.md) ve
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
`--json` sonucu JSON olarak yazar; çıkış durumu 0 sağlam, 1 bozuk, 2 okunamıyor ya da trafik geçmişi değil);
`ser2netweb history export <klasör | zip> --format BİÇİM [--from --to --session --dir --type
--text --hex --can-id --can-mask --modbus --content hex|text|both --encoding KODLAMA --utc
--gzip -o DOSYA]` her indirme biçimini yazar (`--content` ve `--encoding`: metin biçiminde
baytlar onaltılık, metin ya da ikisi birden, ve metnin kodlaması, bir eşlemenin konsolundaki
gibi). `-o` ile verilen dosya, yenisi tamamlanınca değiştirilir; dışa aktarma başarısız olursa
olduğu gibi kalır (yeni dosya aynı klasörde oluşturulur, klasör yazılabilir olmalıdır).
Okunan geçmişin kendisi çıktı olamaz.

## Diğer düğümler ve Tüm geçmiş

Her düğüm kendi hatlarının geçmişini tutar; her düğüm diğerlerininkini de kendi üzerinden
okuyarak gösterir:

![Tüm geçmiş: bu düğümün ve bir LAN cluster düğümünün hatları](../../screenshots/tr/10-history-overview.png)

- **LAN cluster** (cluster açıkken): cluster panelinde bir cluster düğümünün eşlemesindeki
  **Geçmiş**, o hattın Geçmiş sekmesini açar (`/history/nodes/<düğüm kimliği>/<hat>`):
  oturumları, olayları, Doğrula ve indirmeleriyle. Bunlar hattın sahibi olan düğümden,
  burada işlem yapan kullanıcıyı ve rolünü bildiren imzalı cluster istekleriyle (2.8'in ham
  anahtarıyla asla) istenir; **o düğüm onlara kendi kurallarını uygular** — bir viewer orada
  da trafik almaz — ve bir indirmeyi denetim kaydına `cluster-peer:<bu düğüm>/<kullanıcı>`
  olarak yazar. Bağlantıya dikkat: düz HTTP sunan cluster düğümleri başka bir düğümün
  hattının trafiğini (yazılan parolalar dahil), eşlemelerin ayarlarını zaten taşıdıkları gibi,
  ağda açık metin olarak taşır — bunun önemli olduğu yerde cluster düğümlerinde *Yönetim
  arayüzü için TLS*'i açın.
- **Uzak düğümler** ([Filo güncellemeleri](fleet-updates.md#filo-güncellemeleri)'nde adres ve token'la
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
  3'ü bir kullanıcının ya da token'ın (sonra `429`); diğer düğümlerin hatlarının zincir
  denetimleri de bu yerleri kullanır. İki düğümün denetim kaydında da yer alır
  (buradaki `history_export` düğümü adlandırır).
- **Bir cluster düğümünün hattını okumak** (oturumları ve olayları) için kullanıcı ya da token
  başına aynı anda 2 yer vardır; cluster düğümlerine geçmişleri için giden tüm isteklerin
  toplam 6 yeri vardır, böylece cluster'ın geri kalanını bekletmezler. Birkaç saniye içinde yer
  bulamayan bir okuma `429` yanıtını verir: birazdan yeniden deneyin.
- **3.6.0 öncesi bir düğümün** okunacak geçmişi yoktur: hattının sayfası ve Tüm geçmiş
  *Geçmiş için <düğüm> üzerinde 3.6 gerekir* der (REST: `501 old_node`).

Üst çubuktaki **Tüm geçmiş** (`/history`; 3.8.0 öncesinde *Geçmiş* bağlantısı ve *Geçmişe
genel bakış* sayfası) her düğümün — bu düğüm,
cluster'ınkiler ve uzak düğümler — her hattını gösterir: düğümü, türü, sınırından kullanılan boyutu,
kapsamı, özet zinciri durumu ve **son arşivi** ile (bir [arşiv hedefine](archives.md) son
yükleme, varsa; yoksa boş). Silinen hatlar işaretlenir, okunamayan bir düğüm nedeniyle
adlandırılır. Bir hat, Geçmiş sekmesini açar. **Oturumlarda ara**, her düğümdeki oturumları
adrese, kullanıcıya, türe ve zaman aralığına göre bulur — kim hangi hatta, nereden ve ne zaman
konuştu, trafiğin kendisi asla — en yeniden başlayarak, her biri hattına bağlantılı.

## Metrikler ve bildirimler

`/metrics` her hat için `ser2net_history_bytes`, `ser2net_history_limit_bytes`,
`ser2net_history_coverage_seconds`, `ser2net_history_recording`, `ser2net_history_paused`,
`ser2net_history_chain_ok` (denetlendikten sonra) ve açılıştan beri
`ser2net_history_written_bytes_total`, `ser2net_history_gaps_total` ve
`ser2net_history_dropped_total{unit="bytes|frames|records"}` verir. *history_paused* (bir
hattın geçmişi yazılamıyor), *history_gap* (kaydedemediği trafik) ve *history_broken* (özet
zinciri) bildirimleri *Ayarlar → Bildirimler*'de (*Trafik geçmişi ve arşiv* altında)
işaretlenene kadar kapalıdır.

**Kişisel veri:** geçmiş kullanıcı adlarını, istemci adreslerini ve operatörler ile adminlerin
görebileceği şekilde trafiği olduğu gibi tutar; bir cihaza yazılan parolalar dahil (hiçbir şey
maskelenmez). Bkz. [PRIVACY.md](../PRIVACY.md); bu fazlaysa bir hat için kapatın ya da
küçültün.

---

**Sonraki:** [Arşiv hedefleri](archives.md) · **İlgili:** [Seri ve ağ hatlarının trafik geçmişi](line-history.md) · [REST API](rest-api.md)
