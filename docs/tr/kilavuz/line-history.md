---
title: "Seri ve ağ hatlarının trafik geçmişi"
description: "Bir seri ya da ağ eşlemesinin trafik geçmişine neleri kaydettiği (oturumlar, veri, hat olayları) ve bir kısmının sanal cihaz olarak nasıl oynatıldığı."
---

**🌐 [Türkçe](line-history.md) · [English](../../user-guide/line-history.md)**

# Seri ve ağ hatlarının trafik geçmişi

Her eşleme bir trafik geçmişi tutar (varsayılan olarak açık, hat başına 100 MB,
`data/history/`): hatta kimin konuştuğu, ne zaman, cihaza ne gidip ne geldiği. Bu sayfa bir
seri ya da ağ hattının neleri kaydettiğini ve bir kısmının sanal cihaz olarak nasıl geri
oynatıldığını anlatır; Geçmiş sekmesi, indirmeler, boyut ayarları ve yetkiler geçmişin
kendisiyle birlikte [Trafik geçmişi](traffic-history.md) sayfasında anlatılır.

## Neler kaydedilir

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
| `modbus-tcp` | bir Modbus geçidinin master'ı (Modbus/TCP ya da TCP üzerinden RTU: `framing` `rtu`) | — |
| `mqtt`, `sparkplug` | MQTT'den gelen yazmalar (`<base_topic>/tx`, bir noktanın `/set`'i) ya da Sparkplug B DCMD'leri | — (broker'ın istemcilerini broker bilir) |
| `console` | web konsolu (yazabilir: operatörler ve yöneticiler) | oturum açmış kullanıcı |
| `web` | bir hex görünümü ya da eşleme formundaki Modbus deneme okuması | oturum açmış kullanıcı |
| `job` | çalıştığı sürece bir konsol komutu, dizisi ya da dosya aktarımı veya bir önyükleyici ortamı işi (`job`: kimliği; gönderdikleri, BREAK'leri, aldıkları) | onu başlatan (bir hesap ya da bir token) |

Bir [cihaz token'ının](ai-assistants.md) (yapay zekâ asistanı, test düzeneği; 3.14.0'dan beri)
oturumunda ayrıca token'ın adı `assistant` olarak bulunur ve sayfalar onu *AI: ad* diye gösterir;
`auth` değeri, öteki token'larınki gibi `token`'dır.

**Trafik.** Seri porta ulaşan her şey, gönderen oturumun adına *cihaza* olarak kaydedilir;
ser2netweb'in kendisininkiler (sorgu dizesi, `openstr`, `closestr`, bir Modbus geçidinin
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
| `serial-setting` | bir RFC 2217 istemcisi bir ayarı ya da hattı değiştirdi (ayar, değer, önceki değer; port almadıysa `refused`), oturumunun adına, ya da bir iş DTR veya RTS'yi ayarladı (bir kartın sıfırlanması), işin adına, ya da bir kullanıcı veya REST çağrısı ayarladı (3.13.0; `action`: hat eyleminin adı); istemci ayrıldıktan sonra `serial-settings-restored` |
| `break` | bir seri BREAK (bir telnet istemcisinin, web konsolunun, bir işin) |
| `mark` | bir kullanıcının, betiğin ya da CI işinin koyduğu bir işaret (3.13.0; `text` ve `mark`: id'si): bkz. [İşaretler](traffic-history.md#işaretler) |
| `kick`, `refused` | yer açmak için atılan bir istemci (kendi oturumunun adına), izin listesi, en çok bağlantı sayısı ya da kapalı port yüzünden geri çevrilen bir bağlantı ya da datagram: adres ve neden başına dakikada en çok bir, hat başına dakikada en çok 20; kaç tanesinin atlandığı (`held`) ve kaç adresten geldiği bir sonrakiyle ya da dakika bitince (`why`: `held back`; en çok yeniden deneyen adreslerle `repeated` ve `repeats`) kaydedilir, böylece içeri alınmayan gönderenler geçmişi dolduramaz |
| `write-refused` | geri çevrilen bir yazma: MQTT'den ya da Sparkplug B'den (salt okunur, geçersiz, çok uzun, meşgul), salt okunur bir Modbus geçidinin geri çevirdiği bir istek, yalnızca dinleyebilen bir istemcinin girdisi; bir iş portu tutarken atılan baytlar ya da bir BREAK (`why` `held`, `job`: kimliği, `source`, `bytes`), oturum ve iş başına bir kez: toplamlar işin `hold-end`'inde |
| `live-change`, `start`, `stop`, `restart` | bir eşleme ya da CAN hattı oluşturuldu, değiştirildi ya da silindi (canlı; config.json'ın yeniden okunması, bir yedekten geri yükleme ve değişiklik geçmişinden geri yükleme ile, eşlemelerde içe aktarma ile de: `via`, `version`; değişen bir CAN hattında `sections`), başlatıldı, durduruldu, yeniden başlatıldı; hiçbir şey değişmeden kaydedilen bir form bir şey kaydetmez |
| `save-default`, `revert` | bir canlı değişiklik varsayılan olarak kaydedildi ya da geri alındı |
| `capture-start`, `capture-end` | süreli bir kayıt başladı, durduruldu ya da süresi doldu |
| `replay-start`, `replay-client`, `replay-end` | hattın bir oynatması (aşağıda) |
| `job-start`, `job-end` | bir konsol komutu, dizisi, dosya aktarımı ya da önyükleyici ortamı işi başladı ya da bitti, kendi oturumunda (`job`, `job_kind`, `title`; bitişte: `state`, `reason`, `bytes_sent`, `discarded`, operatör ve adminler için bir de trafiği hiçbir zaman alıntılamayan `detail`; trafik işin sonucundadır) |
| `hold-start`, `hold-end` | bir iş portu yalnızca kendisi için aldı ya da bıraktı; bitiş, o arada diğer yazanların gönderip kaybettiklerini söyler (`discarded`: bayt; `sources`: kimden, bayt, BREAK, ayar değişikliği, mesaj sayısıyla) |
| `content-match`, `content-rule-off` | bir içerik uyarısının kuralı eşleşti (3.6.1'den beri), eşleştiği trafiğin zamanında: `rule` (adı, yoksa kısaltılmış deseni), `rule_index` (0'dan), `match` (`text`, `regex`, `hex`), `direction` (`from_device`, `to_device`; seriden seriye bir köprüde `from_device` A portunun gönderdiğidir); alıntı yok, çünkü izleyiciler hat olaylarını görür. Trafiğin 10 saniyesinde kural başına en fazla 10; bir kuralın fazlası 10 saniyesi bitince kaydedilir (`why`: `held back`, `held`), hat başına dakikada en fazla 60 (sonra dakika bitince `held` ile bir `held back`); kapatılan bir kural (`reason`) — bkz. [Trafik içeriği uyarıları](content-alerts.md) |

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

## Sanal cihaz olarak oynatma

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

---

**Sonraki:** [Konsol komutları ve diziler](console.md) · **İlgili:** [Trafik geçmişi](traffic-history.md) · [Arşiv hedefleri](archives.md) · [Trafik içeriği uyarıları](content-alerts.md)
