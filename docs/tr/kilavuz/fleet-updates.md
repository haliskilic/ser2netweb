---
title: "Otomatik kurulum, güncelleme halkaları, filo"
description: "Kurallarla kendiliğinden kurulan yama sürümleri, birkaç düğümün önce aldığı güncelleme halkaları ve birçok düğüm için Filo güncellemeleri sayfası."
---

**🌐 [Türkçe](fleet-updates.md) · [English](../../user-guide/fleet-updates.md)**

# Otomatik ve filo güncellemeleri

Kurallarla kendiliğinden kurulan yama sürümleri, bir sürümü önce alan düğümler ve birçok düğümün güncellemeleri için tek bir sayfa.

## Otomatik kurulumlar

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
  CAN adaptörü, bir yakalama, bir tekrar oynatma, bir iş (konsol dizisi ya da dosya aktarımı
  da), bir zaman çizelgesi kaydı, bir
  eşlemenin zamanlı yakalaması, onay bekleyen bir içe aktarma; varsayılan olarak
  kaydedilmemiş canlı değişiklikler onu bekletmez: log satırı yeniden başlatmanın kaç
  tanesini düşürdüğünü söyler); öyleyse pencere bitene kadar
  beş dakikada bir yeniden bakar, sonra bir sonraki pencereyi bekler.

Sonra bir adminin *Kur*'u gibi kurar (yedek, devir, yeni sürümün kendi kontrolü, geri alma);
denetim kaydında (`update_install`) isteyen olarak `auto` yazar. Her sürüm için her pencerede
bir kez dener: devredilemeyen bir kurulum (örneğin indirilmiş dosya doğrulandıktan sonra
değişmiştir: yeniden indirilir) bir sonraki pencerede yeniden denenir; geri alınan ya da başarısız olan
kendiliğinden yeniden denenmez (bir admin kurabilir), bir adminin elle geri döndüğü sürüm de
öyle. Root'un güncelleyicisi kaynaklarına yalnızca o anda soramadıysa (bağlantı yok, GitHub'ın
istek sınırı) hiçbir şey başarısız olmamıştır: bir sonraki pencere yeniden dener, bir dağıtım
onu isteyebilir ve ana halka onu tutmaz. Ayarlar → *Güncellemeler* ve panodaki
şerit neyi ve ne zamandan itibaren beklediğini söyler.

**Onaylar.** Ara ya da büyük bir sürüm ve bu düğümün kendisinin doğrulamadığı bir sürüm bir
adminin onayını bekler: şerit ve Ayarlar → *Güncellemeler* nedenini söyler (*ara sürüm*,
*yalnızca küme düğümü N tarafından doğrulandı*, *doğrulanmadı*, *GitHub'la
karşılaştırılmadı*); *Kur*'un (şimdi) yanında **Bakım penceresi için onayla** vardır.
Onaylanan bir sürüm bir sonraki pencerede yukarıdaki kurallarla kurulur (`auto (approved by
<admin>)` olarak; doğrulanamamış olan o zaman indirilir ve onay `staged.json`'unda tutulur);
**Onayı geri çek** onu geri alır. Bir onay bu düğümde tek bir sürüm ve verildiği nedenler
içindir: bunlara bir yenisi eklenirse (örneğin doğrulanmışken onaylanan bir ara sürüm sonraki
bir kontrolde *doğrulanmadı* olursa) sürüm yeni bir onay bekler. Onay `update-state.json`'da
ve denetim kaydında (`update_approve`, `update_unapprove`) tutulur; o sürüm kurulunca ya da
kontrol başka bir sürüm önerince düşer. *Yeni ser2netweb sürümü* bildirimi ve log böyle bir
sürüm için "approval needed" der.

**Geceleri kapatılan bir düğüm.** *Bu düğüm penceresi sırasında kapalıysa*
(`window.missed`): *bir sonraki pencereyi bekle* (`wait`, varsayılan) ya da *başladıktan kısa
süre sonra kur* (`at-start`): son penceresi sırasında çalışmayan (ya da yalnızca son beş
dakikasında çalışan) veya onu uykuda geçiren bir düğüm, açılışından on dakika sonra, aynı
kurallarla, bir sonraki pencere başlayana kadar kurar. O sırada çalışan bir düğüm, modu ya da
penceresi o zaman başka olsa da, hiçbir şey kaçırmamıştır.

**Başka düğümler.** *LAN cluster'ın başka bir düğümünün bir yöneticisi burada bir sürüm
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

## Güncelleme halkaları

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
  kontrolü hâlâ sürüyorduysa sürümü bekletir. Bir sürüm önerilirken bir hafta boyunca ses
  gelmeyen düğüm unutulur; önerilen sürüm olmadan geçen süre sayılmaz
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
([*Kümeyi güncellemek*](updates.md#kümeyi-güncellemek)) da sorulmaz. Ara ya da büyük bir sürümün **onayı**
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
halkadaki bir düğüm bu yanıtları yalnızca bir sürüm önerilirken (*Otomatik* modda, erken
halkayı bir sonraki sürüm gelmeden tanımak için, her zamanlanmış kontrolden sonra da bir kez)
ve yalnızca bağlantısı küme anahtarıyla imzalı düğümlerden okur; başka hiçbir şey sorulmaz, hiçbir şey LAN'ın dışına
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

## Filo güncellemeleri

![Filo güncellemeleri](../../screenshots/tr/07-fleet.png)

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
- **Dağıt**, küme panelinin dağıtımıdır ([*Kümeyi güncellemek*](updates.md#kümeyi-güncellemek)), işaretli düğümler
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
*Kur* ve *Dağıt* yalnızca o düğümün admini izin verdiyse (*LAN cluster'ın başka bir
düğümünün bir yöneticisi burada bir sürüm kurdurabilsin*, `allow_peer_install`); *Şimdi kontrol et*
ve *Onayla* da aynı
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
    o zaman o düğümün [trafik geçmişini](traffic-history.md#diğer-düğümler-ve-tüm-geçmiş) de gösterir;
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
  (*Kapsamlar (aşağıda işaretle)* rolü) ve kapsamları o düğümde yerinde değiştirilir
  (adminince, satırındaki *Kapsamlar…* ile; hiçbir API token'ı değiştiremez): yeni token yok,
  burada yeniden eklemek yok. Tablonun *token:* satırı onları adlandırır.
- **Sertifikalar.** İlk temastan itibaren bu düğüm uzak düğümle yalnızca o zaman onaylanan
  sertifikayı sunduğu sürece konuşur (parmak izi `tls_sha256` olarak tutulur) — self-signed
  bir sertifika olabilir — ya da bu sistemin güvendiği bir CA'nın adresteki sunucu adı için
  verdiği bir sertifikayı. Başka bir sertifika (*Üret*'ten sonra yeni bir self-signed ya da
  araya giren başka bir sunucu) daha hiçbir şey, token da gönderilmeden reddedilir: tablo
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
ekleyin; IPv6'nın link-local bir aralığı, fe80::, da reddedilir: adreslerine bir ağ arayüzü
belirtilmeden ulaşılamaz), en çok dört portta (varsayılan 8080, 8443, 443). Her adrese
`GET /api/v1/health` sorulur — token yok, parola yok — önce HTTPS, sonra HTTP ile, kısa zaman aşımlarıyla ve aynı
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

---

**Sonraki:** [Yükseltme](upgrading.md) · **İlgili:** [Güncellemeler](updates.md) · [LAN cluster](cluster.md) · [Yapılandırma & durum dosyaları](configuration.md)
