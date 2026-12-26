---
title: "ser2netweb'i yükseltme: neler değişir, geri dönme"
description: "ser2netweb 3.x yükseltmesi neleri değiştirir: ilk başlatmada config.json, REST API uyumluluğu, web arayüzü, bir sürüm geri dönme, karışık sürümlü kümeler."
---

**🌐 [Türkçe](upgrading.md) · [English](../../user-guide/upgrading.md)**

# Yükseltme

Eski bir 3.x sürümü bugünkü sürüme yükseltildiğinde neyin değiştiği ve nasıl geri dönüleceği.
Bir sürümün size nasıl ulaştığı ve nasıl kurulduğu [Güncellemeler](updates.md) sayfasındadır;
her sürümün kendi notları, *Upgrading from …* ve *Going back to …* satırlarıyla birlikte,
[değişiklik günlüğündedir](../../../CHANGELOG.md) (İngilizce). ser2netweb adını almadan
önceki son sürüm olan 2.9.x'ten geliyorsanız, *2.9.x'ten yükseltme* ile başlayın:
[Servis olarak çalıştırma](service.md#29xten-yükseltme), [Docker](../DOCKER.md#29xten-yükseltme)
ya da [Windows](../WINDOWS.md#2xten-yükseltme-ser2net-adlı-servis).

Kısacası: `config.json` ve veri klasörü olduğu gibi kullanılır, eski sürümün yazdığı dosya
`backups/` içinde kalır, REST API yalnızca eklenerek büyür ve bugünkü sürümden önceki ara
sürüm yükseltilmiş dosyalarla da başlar.

## Nasıl yükseltilir

| Kurulum | Nasıl | Ayrıntısı |
|---|---|---|
| Windows servisi, `ser2netweb-install.sh` ile kurulmuş Linux binary'si | panodaki şeritte ya da Ayarlar → *Güncellemeler*'de *Kur* veya `ser2netweb --update`; kendiliğinden yeniden başlar ve yeni sürüm eskisi gibi çalışmazsa önceki sürümü geri koyar | [Güncellemeler](updates.md) |
| Elle çalıştırılan Windows exe'si ya da Linux binary'si, pip / pipx | aynısı, ardından ser2netweb'i yeniden başlatın | [Güncellemeler](updates.md) |
| `.deb` / `.rpm`, APT / DNF / zypper depoları | paket yöneticisi; yeni bir paket çalışan servisi yeniden başlatır | [Linux paket depoları](../PACKAGES.md#güncelleme) |
| winget, Scoop, Chocolatey | paket yöneticisi; Windows servisi için `--install-service` yeniden | [Windows](../WINDOWS.md#servisi-yükseltme) |
| Docker | `docker compose pull && docker compose up -d`; `/data` birimi olduğu gibi kullanılır | [Docker](../DOCKER.md) |
| Homebrew, AUR, snap, bir dağıtımın paketi | kendi aracı, güncelleme şeridinin gösterdiği komutla | [Güncellemeler](updates.md) |
| Kaynak checkout'u | `git pull` (ya da yeni kaynak eskisinin üzerine açılır), ardından yeniden başlatma; ilk başlatma `lib/`'i yeniler | [Kurulum & Çalıştırma](install.md#kaynak-kurulumu-yükseltmek) |
| LAN cluster | düğüm düğüm, ya da bir düğümden *Düğümleri güncelle…* ile | [Kümeyi güncellemek](updates.md#kümeyi-güncellemek), [Kümeyi yükseltme](cluster.md#kümeyi-yükseltme) |

Yeniden başlatmadan önce korumak istediğiniz canlı değişiklikleri varsayılan olarak kaydedin
([Canlı ve varsayılan ayarlar](live-settings.md)): yeniden başlatma varsayılan ayarları
çalıştırır, güncelleme penceresi de kaybolacak canlı değişiklikleri listeler. Geri dönüş yolu
bırakmak için önce veri klasörünü kopyalayın ([Geri dönme](#geri-dönme)).

## İlk başlatma neleri değiştirir

Elle bir şey yapmak gerekmez: yeni bir sürüm eskisinin yazdığı `config.json`'u okur ve
taşınması gerekeni ilk başlatmasında bir kez taşır. `config.json` her kaydedilişinde dosya
`backups/` içinde saklanır (2.9.0'dan beri en yeni yedek her zaman güncel dosyadır), bu yüzden
eski sürümün yazdığı dosya orada kalır: Ayarlar → *Yapılandırma yedekleri* yedekleri her birini
yazan sürümle listeler; indirilebilir ya da geri yüklenebilir
([Yapılandırma & durum dosyaları](configuration.md)). Web arayüzünden ya da `--update` ile
kurulan bir güncelleme de, kurucu devralmadan önce `config.json`'u `backups/` içine koyar.

Bir sürümün satırı, o sürüm atlansa da geçerlidir (3.5'ten 3.12'ye: 3.6.0'dan itibaren her
satır):

| Sürüm | İlk başlatması neyi değiştirir |
|---|---|
| 3.14.0 | verilerde hiçbir şey; biri oluşturana kadar asistan token'ı yoktur, diğer bütün token'lar `/mcp`'de yalnızca okumaya devam eder ([Laboratuvarda yapay zekâ asistanları](ai-lab.md)). `/assistants` artık web arayüzünün bir sayfasıdır: yolu bununla başlayan bir *Genel URL* günlüğe bir not yazılarak dikkate alınmaz; önce başka bir yol seçin |
| 3.13.0 | verilerde hiçbir şey; konsollar, izleyicilerinki de, cihazın son çıktısıyla açılır (`options.console_replay_kb`: `0` kapatır, [Konsol](console.md)); her tek oturum açma hesabı bir sonraki girişte sağlayıcıdaki kişisine bağlanır ([Tek oturum açma](../SSO.md)) |
| 3.12.1 | verilerde hiçbir şey; bir not, artık yazıldığı gibi gönderilen çift parantezli kayıtlı konsol komutlarını ve dizilerini adıyla bildirir ([Konsol](console.md)) |
| 3.12.0 | verilerde hiçbir şey; her çerçeveyi doğrulayan bir adaptördeki her CAN hattı *Tek gönderen için grup gönderimi* 8 ms ile gönderir (`tx.burst_ms`, `config.json` dosyasının bir sonraki kaydında yazılır): `0` önceki zamanlamayı korur ([CAN hattı](../CAN.md)) |
| 3.11.0 | yapılandırmada ve verilerde hiçbir şey |
| 3.10.0 | yapılandırmada ve verilerde hiçbir şey |
| 3.9.0 | başlatmada hiçbir şey; bir yönetici [değişiklik geçmişinde](change-history.md) bir sürümü koruduğunda `backups/kept.json` oluşur |
| 3.8.0 | **her eşleme kendi önyükleyici ayarlarını alır** (`config.json`'da `bootenv.boards`): varsayılan ortamı olan bir eşleme o profilin ayarlarını, önyükleyicisi daha önce kullanılmış olan (anlık görüntüler, kaydedilmemiş değişiklik işareti, bir güç açma isteği, bir önyükleyici işi) U-Boot'u yerleşik ayarlarla, geri kalan her eşleme *yok*'u alır. `config.json` bir kez kaydedilir (önceki dosya `backups/` içinde), başlangıç günlüğü ayar alan her eşlemeyi adıyla yazar, `bootenv_board_migrated` denetim kaydı da *yok* alanlar dahil hepsini sayar; bir 3.7 `config.json`'unu geri yüklemek ya da yeniden yüklemek de aynısını yapar. Eşleme → **Diğer** → **Düzenle** → **Önyükleyici**'den kontrol edin ([Önyükleyici ortamı](bootloader.md)) |
| 3.7.0 | hiçbir şey: Syslog akışı açılana kadar kapalıdır |
| 3.6.0 | **trafik geçmişi her eşleme ve CAN hattı için açıktır**, her biri `data/history/` içinde 100 MB'a kadar; bir yönetici panoda bir kez bir bildirim görür, `config.json` ise ancak bir geçmiş ayarı değişince `history` bölümü alır ([Trafik geçmişi](traffic-history.md)). Yeni klasörler `jobs/`, `bootenv/`, `transfers/`; kapsamlı token'lar `scope`'un yanında `scopes` alır |
| 3.5.0 | hiçbir şey: her düğüm, eskisi gibi beklemeden ana güncelleme halkasında başlar; *Filo güncellemeleri* bir yönetici bir düğüm ekleyene kadar boştur |
| 3.4.0 | `config.json`'un biçimi aynı kalır; o andan sonra yapılan bir değişiklik varsayılan olarak kaydedilene kadar canlıdır. systemd altındaki Linux binary'si: güncelleyicinin unit'leri için o sürümün `ser2netweb-install.sh`'ını bir kez çalıştırın |
| 3.3.0 | güncelleme kontrolü açıktır (*Bildir* modu, GitHub'dan, günde bir): Ayarlar → *Güncellemeler* → *Mod* → *Kapalı* onu kapatır ([Güncellemeler](updates.md)) |
| 3.2.0 | bir CAN hattı eklenene kadar hiçbir şey; elle kopyalanmış bir systemd unit'i CAN soketleri için yenisini ister; yolu `/can` ile başlayan bir genel URL sıfırlanır |
| 3.1.0 | hiçbir şey: yeni ayarlar açılana kadar kapalıdır |

## REST API uyumluluğu

`/api/v1`'deki REST API'nin kendi sürümü vardır ve 3.x içinde yalnızca ara sürüm numarasıyla
büyür: bir sürüm yol, alan ve sorgu parametresi ekler, hiçbirini kaldırmaz; böylece eski bir
sürüm için yazılmış bir istemci çalışmaya devam eder
([kural](../../../CONTRIBUTING.md#yükseltmeleri-sorunsuz-tutan-kurallar)). `GET /api/v1/info`
bir istemciye, yazılımın sürümünü ayrıştırmasına gerek kalmadan neyi kullanabileceğini söyler:
`version` (ser2netweb'in), `api` (REST API'nin) ve `features` (1.0.0'ın ötesinde sunduğu;
`preview` içinde de olanlar çalışır ve testlidir, yine de değişebilir). Sürüm numarasını değil,
özelliği sorun:

```bash
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/v1/info
# {"version": "3.13.0", "api": "1.14.0", "features": ["warnings", "changed", …], "preview": ["bootloader-env", "bootloader-board"], …}
```

| Sürüm | REST API | Eklediği özellikler |
|---|---|---|
| 3.0.x | 1.1.0 | `warnings`, `changed`, `if-match` (2.9.0'ın API'si) |
| 3.1.x | 1.2.0 | `traces`, `capture`, `pools` |
| 3.2.0 | 1.3.0 | `can`, `can-lend`, `can-record` |
| 3.3.x | 1.6.0 | `updates`, `update-install`, `update-auto`, `update-rollout` |
| 3.4.x | 1.7.0 | `live-settings` |
| 3.5.0 | 1.9.0 | `update-rings`, `fleet` |
| 3.6.x, 3.7.x | 1.10.0 | `traffic-history`, `history-replay`, `history-archive`, `history-fleet`, `change-history`, `content-alerts`, `console-sequences`, `bootloader-env` (önizleme) |
| 3.8.0 | 1.11.0 | `bootloader-board` (önizleme) |
| 3.9.0 – 3.11.0 | 1.12.0 | `change-history-bootloader`, `import-bootloader`, `config-keep` |
| 3.12.x | 1.13.0 | `can-send-batch` |
| 3.13.0 | 1.14.0 | `exchange`, `lines`, `break`, `console-replay`, `history-marks`, `mcp`, `mqtt-ha-discovery`, `local-echo`, `modbus-holdoff`, `modbus-urgent`, `modbus-rtu-clients`, `modbus-cache`, `modbus-stats` |
| 3.14.0 | 1.15.0 | `assistant-tokens`, `assistants`, `mcp-act` |

### Ölçüldü: 3.10.0'a karşı bir 3.6.1 istemcisi

3.6.1 için yazılmış bir test istemcisi aynı 322 isteği hem 3.6.1'e hem 3.10.0'a (REST API
1.12.0, 3.11.0'daki gibi) gönderdi: 3.6.1'in OpenAPI tanımındaki 222 işlemden 209'u — kurulacak
bir sürüm, uzak bir düğüm, bir dosya aktarımına yanıt veren bir cihaz ya da bir U-Boot kartı
gerektirenler dışında hepsi —, her rolün token'larıyla, kapsamlı, yanlış ve süresi dolmuş
token'larla ve başarısız olması beklenen isteklerle. Her yanıtın durum kodu ve JSON anahtarları
aynıydı, hata yanıtları ve reddedilen token'lar dahil; bir çalıştırmadan ötekine değişen
değerler (zamanlar, sayaçlar) dışında. 3.10.0 yalnızca anahtar ekledi (`GET /config/versions`'ta
`kept`, bir içe aktarmanın satırlarında `bootloader` gibi). Değişen tek yanıtlar aşağıdaki
önyükleyici işleridir.

### Önyükleyici işleri eşlemenin önyükleyicisini ister (3.8.0)

3.8.0'dan beri her eşlemenin kendi önyükleyici ayarları vardır ve önyükleyicisi *yok* olan bir
eşleme her önyükleyici işini reddeder: `GET /api/v1/mappings/{id}/bootenv`, `…/bootenv/{name}`,
`…/bootenv/vars/{name}`, `POST …/bootenv/pull` ve öbür işler, 3.7'nin bir iş başlattığı
(`202`) yerde `{"error": "no_bootloader", "detail": "this mapping has no bootloader configured"}`
ile `409` yanıtı verir. Yükseltme, varsayılan ortamı olan ya da önyükleyicisi daha önce
kullanılmış her eşlemeye ayar verir (yukarıda); böylece bir betik kullandığı kartlarda
çalışmaya devam eder. Bir betiğin ilk kez eriştiği bir eşlemenin önce bir önyükleyicisi
olmalıdır: bir yönetici onu eşleme → **Diğer** → **Düzenle** → **Önyükleyici**'den seçer ya da
bir yönetici token'ıyla:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"type": "uboot"}' http://127.0.0.1:8080/api/v1/mappings/<id>/bootloader
```

Böyle bir eşlemeye verilen bir varsayılan ortam (`PUT /api/v1/mappings/{id}/bootenv/default`)
saklanır ama ona önyükleyici vermez. Önyükleyici ortamı bir önizlemedir (`GET /api/v1/info`'da
`preview`): [Önyükleyici ortamı](bootloader.md).

### 3.3 ya da daha eski sürümler için yazılmış betikler

3.4.0'dan beri REST API üzerinden yapılan bir eşleme ya da CAN hattı değişikliği *canlıdır*:
hemen çalışır, ama değişiklik varsayılan olarak kaydedilmezse sonraki başlatma yine
`config.json`'daki varsayılanı çalıştırır — `POST /api/v1/mappings/{id}/save-default`,
`POST /api/v1/can/buses/{id}/save-default`, birden çoğu için `POST /api/v1/live-changes/save-default`.
İstekler ve yanıtlar bunun dışında 3.3'tekilerdir. 3.4.1'den beri bir başlatma ya da durdurma
artık olamayacak olan `warning` ile yanıt vermez. [Canlı ve varsayılan ayarlar](live-settings.md).

## Web arayüzünde fark edecekleriniz

- **3.4:** satırlarda *Canlı değişiklik* ve *Canlı eklendi* işaretleri; her satırda ve
  listelerin üstündeki şeritte *Varsayılan olarak kaydet* ve *Varsayılana dön*.
- **3.6:** eşleme satırında ve üst çubukta **Geçmiş**, CAN hattı sayfasında bir **Geçmiş**
  sekmesi; Ayarlar → *Trafik geçmişi*.
- **3.8:** satırdaki *İzle* artık **Konsol**; *Log* ve *Trace* düğmeleri **Geçmiş**'in sekmeleri
  oldu (*Trafik geçmişi*, *Günlük*, *Dosyaya kayıt*); üst çubuktaki *Geçmiş* artık **Tüm
  geçmiş**. **Önyükleyici** sayfası kalktı: profiller ve sıfırlama kuyruğu Ayarlar →
  *Önyükleyici profilleri*'nde, bir kartın anlık görüntüleri ve işleri konsolunun
  *Önyükleyici…* bölmesinde, bir eşlemenin kendi ayarları **Düzenle** → **Önyükleyici**'de.
- **3.10:** yeni bir görünüm (daha büyük yazı, simge ve sözcükle durum etiketleri, kırmızı
  tehlikeli işlem düğmeleri), eşlemelerin üstünde bir özet şeridi ve her satırda
  *Başlat/Durdur*, *Konsol*, *Geçmiş* ve bir **Diğer** menüsü (*Yeniden başlat*, *Önyükleyici*,
  *Düzenle*, *Kopyala*, *Varsayılan olarak kaydet* / *Varsayılana dön*, *Sil*). Eşleme formu
  önce temel ayarları gösterir, diğerlerini katlanmış bölümlere koyar; LAN cluster paneli
  katlanabilir; bir yükseltme boyunca açık kalan pano kendini yeniden yükler.
- **3.11:** CAN hattı formu eşleme formu gibi düzenlendi (bölümler, "N değişiklik", altta bir
  çubuk); CAN hatları listesi ve küme panelindeki eş satırları **Diğer** menüsünü aldı;
  Ayarlar'da bölümlerinin bir dizini var (dar bir pencerede *Bu sayfada*).

## Geri dönme

**Kural:** bugünkü sürümden önceki ara sürüm, bugünkü sürümün yazdığı dosyalarla başlar.
Bilmediği ayarları başlarken bildirir (günlükte ve Ayarlar'da), onlarsız çalışır ve
`config.json`'u ilk kaydedişinde onları dışarıda bırakır; yeni dosya `backups/` içinde kalır,
tekrar yükselttikten sonra Ayarlar → *Yapılandırma yedekleri*'nden geri yüklenebilir. Her
geri adımda kaybolanlar (değişiklik günlüğünün *Going back* satırları ve her sürümün
eklediği ayarlar):

| Geri dönüş | Kaybolan |
|---|---|
| 3.14 → 3.13 | asistan token'ları: 3.13 onları yok sayar, yani orada çalışmazlar, ve `config.json` dosyasını yazınca (belki ilk açılışında) atar; açma ayarları, bütün asistanların duraklatılması ve asistanlara kapatılan hatlar da onlarla gider; LDAP ya da SSO hesaplarının erişim token'larının kaç gün sonra beklemeye geçtiği (`personal_token_idle_days`): orada yeniden çalışırlar |
| 3.13 → 3.12 | 3.13'ün ayarları: e-posta kayıtlı SMTP sunucusuna döner, tek oturum açma grupların ve varsayılan rolün izin verdiği herkesi alır ve hangi hesabın kime ait olduğunu unutur; DTR / RTS adımı ya da BREAK süresi içeren diziler kitaplıkta kalır ama çalışmaz. Önce *Home Assistant'a tanıt* ayarını kapatın, yoksa varlıkları orada kalır |
| 3.12 → 3.11 | CAN hatlarının *Tek gönderen için grup gönderimi* ayarı (`tx.burst_ms`): 3.11 yalnız pencereyle gönderir, daha yeni dosya geri yüklenmezse bir sonraki 3.12 başlangıcı yeniden 8 ms yapar; REST gönderimlerinin yalnızca bellekte tutulan kayıtları (`batch`) |
| 3.11 → 3.10 | hiçbir şey |
| 3.10 → 3.9 | hiçbir şey (küme panelinin katlanmış durumu tarayıcıda tutulur) |
| 3.9 → 3.8 ya da 3.7.2 | korunan sürümlerin işaretleri: `backups/kept.json` yok sayılır, böylece korunan bir yedek de diğerleri gibi budanır (gerekenleri önce `backups/` dışına kopyalayın); bir 3.9 dışa aktarımı önyükleyicileri olmadan içe aktarılır |
| 3.8 → 3.7.2 | eşlemelerin önyükleyici ayarları: 3.7.2 profillerin kendi ayarlarıyla çalışır ve onları ilk kaydedişinde dışarıda bırakır; sonraki 3.8 başlatması onları profillerden yeniden kurar, yani o arada yapılan değişiklikler gider |
| 3.7 → 3.6 | Syslog ayarları (`syslog`) |
| 3.6 → 3.5 ya da daha eskisi | ilk kaydedişte `history` ayarları, konsolun kayıtlı komutları (`console_library`), önyükleyici profilleri ile eşlemelerin varsayılan ortamları (`bootenv`) ve eşlemelerin içerik uyarısı kuralları; `data/history/` ise kalır; *Geçmiş: okuma* ya da *Önyükleyici: uygula* (`bootenv-apply`) kapsamlı token'lar orada çalışmaz, birkaç kapsamı olan bir token yalnızca filo kapsamıyla çalışır (filo kapsamı olmayan çalışmaz). 3.6'ya dönülünce her hat varsayılan boyutla yeniden kaydeder, bir yöneticinin kapattığı hat da |
| 3.5 → 3.4 ya da daha eskisi | güncelleme halkası ayarları, *Filo güncellemeleri*'nin uzak düğümleri ve kapsamlı token'lar; bu token'lar orada çalışmaz |
| 3.4 → 3.3 ya da daha eskisi | hesapların erişim token'larının anahtarı: token'lar orada yeniden çalışır |
| 3.3 → 3.2 | güncelleme ayarları (`updates`) |
| 3.2 → 3.1 | CAN hatları, hesapların erişim token'ları ve iki CAN bildirim olayı |
| 3.1 → 3.0 | 3.1'in ayarları (darbeli bobinler açık kalır, güvenli değer yazılmaz, süren zamanlı bir kayıt durur); önce veri klasöründen `cert-notices.json`'u silin |

**Daha geriye** gidildikçe kayıplar adım adım toplanır. Eski sürümü kurmadan önce ser2netweb'i
durdurup veri klasörünü kopyalayın; eski sürüm yetmezse o kopyayı geri koyun. 2.9.0'dan önce
en yeni yedek her zaman güncel dosya değildir (2.7.x hiç yedek tutmaz) ve 2.8.1 ile daha
eskileri 2.9'un parola hash'lerini okuyamaz: gerekenler [Yapılandırma & durum
dosyaları](configuration.md)'nda *Eski bir sürüme dönmek* altında ve [Güvenlik](security.md)'te
*Parolalar* altındadır. Güncellemeden önceki program dosyası elle geri dönmek için saklanır
([Güncellemeler](updates.md): `ser2netweb.exe.previous`, `ser2netweb.previous`, pip'in
`updates/previous/` içindeki kopyası).

## Karışık sürümlü bir küme

Küme düğüm düğüm yükseltilirken farklı sürümlerdeki düğümler birlikte çalışmaya devam eder
([Kümeyi yükseltme](cluster.md#kümeyi-yükseltme)):

- **Pano**, daha eski ya da daha yeni bir sürüm çalıştıran eşi etiketler; sürümler farklı
  olduğu sürece bir uyarı onları listeler.
- **Başka bir düğümün eşlemesini düzenlemek:** düzenleyen düğüm kendi formunu kullanır; eski
  bir eş için o eşin saklamadığı ayarları göstermez, yeni bir düğüm de eski bir düğümün
  formunun gönderemediğini korur. 3.10 eşleme formunun alanlarını değil düzenini değiştirdi;
  eski eşler onunla eşleme düzenlemeye devam eder. 3.4.0'dan eski bir düğümden gelen bir
  değişiklik, başlatma ya da durdurma yeni düğümde canlıdır ve orada varsayılan olarak
  kaydedilmezse o düğüm yeniden başlayınca kaybolur.
- **Düğümler arası trafik geçmişi** öbür düğümde 3.6 ya da daha yenisini ister (*Geçmiş için …
  üzerinde 3.6 gerekir*).
- **Güncellemeler:** her düğüm kendisi kontrol eder. *Düğümleri güncelle…* bir sürümü, 3.3.0
  ya da daha yeni olan, yöneticisinin izin verdiği (`allow_peer_install`) ve kurulumu
  kendiliğinden yeniden başlayan (Windows servisi, `ser2netweb-install.sh`'ın Linux binary'si)
  düğümlere kurar; başlatıldığı düğüm en sona kalır
  ([Kümeyi güncellemek](updates.md#kümeyi-güncellemek)). 3.5.0'dan eski düğümlerin
  güncelleme halkası yoktur ve halka için beklemezler; *Filo güncellemeleri* onlara yalnızca
  *Kur* ve *Dağıt* sunar ([Otomatik ve filo güncellemeleri](fleet-updates.md)).

---

**Sonraki:** [Yapılandırma & durum dosyaları](configuration.md) · **İlgili:** [Güncellemeler](updates.md) · [LAN cluster](cluster.md) · [REST API](rest-api.md)
