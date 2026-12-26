---
title: "Yapılandırma ve durum dosyaları"
description: "ser2netweb'in veri klasöründe tuttukları: config.json ve yedekleri, günlükler, trace'ler, trafik geçmişi ve anahtarlar; izinleri ve gizli bilgileri."
---

**🌐 [Türkçe](configuration.md) · [English](../../user-guide/configuration.md)**

# Yapılandırma & durum dosyaları

Tüm durum **veri dizininde** (varsayılan `data/`; `--data-dir`, `--config` verilirse config
dosyasının klasörü). Veri dizini yalnızca sahibe açık kilitlenir (POSIX `0700`; Windows'ta
`icacls` ile sahip/SYSTEM/Administrators), böylece içindeki dosyalar başka kullanıcılarca
okunamaz; Linux/macOS'ta sunucunun oluşturduğu dosyalar da yalnızca sahibine açıktır. Bu,
ser2netweb'in oluşturduğu ya da içinde yalnızca kendi dosyaları (aşağıdakiler) bulunan bir klasör
için geçerlidir: içinde başka dosyalar olan bir klasörün (`--config /etc/ser2netweb.json`, bir ev
dizini) izinlerine dokunulmaz, yalnızca config dosyası (ve `backups/`, `logs/`, `traces/`)
gizli tutulur ve başka hesaplar klasörü kullanabiliyorsa açılış log'u uyarır — ser2netweb'e kendi
klasörünü verin:
- `config.json` — admin IP, parola hash'leri, tüm eşlemeler (atomik yazım) ve ser2netweb'in
  kendisinin kullanması gereken gizli değerler, açık metin olarak (aşağıda *Gizli değerler*).
- `backups/` — her değişikliğin yazdığı `config.json` ve henüz saklanmamışsa yerini aldığı
  hâli (son 50 ve bunların yanında bir adminin [Değişiklik geçmişi](change-history.md)'nde
  koruduğu en fazla 10 sürüm): en yeni yedek her zaman güncel `config.json`'dur. Bir eşlemeyi başlatmak ya
  da durdurmak canlı bir değişikliktir: varsayılan olarak kaydedilene kadar ne
  `config.json`'u ne de bir yedek yazar. Bir eşlemenin zamanlı yakalamasının başı ve sonu
  yeni bir yedek eklemez, en yeni yedeği günceller; böylece gerçek değişikliklerin yedekleri
  listeden itilmez. Saat geri alınsa da yeni yedeğin adı en üstte
  sıralanır (en yeni yedeğin zamanını ve bir sonraki numarayı alır; listede gerçek kayıt
  zamanı da gösterilir). Liste her yedeği hangi
  sürümün yazdığını gösterir. Ayarlar → *Yapılandırma yedekleri*'nden indirilir ya da geri
  yüklenir. Geri yükleme önce giriş ve
  erişim için neyin değişeceğini gösterir, sonra eşlemeleri ve ayarları geri getirir;
  kullanıcı hesapları ve parolaları, REST API token'ları (hesapların kendi token'ları, cihaz
  token'ları ve bunların açık olup olmadığı da) ve cluster anahtarı, onları da geri yüklemek için kutu
  işaretlenmedikçe olduğu gibi kalır (işaretlenirse diğer herkesin oturumu da kapanır). Önizleme, geri
  gelecek ya da değişecek her asistan token'ını hatları ve haklarıyla, kalkacak olanları da listeler
  (3.14.0). Asistanların duraklatılmış ya da bir hattın onlara kapalı olması, kutu işaretlense de şimdiki
  gibi kalır; şu an duraklatılmış bir asistan token'ı da duraklatılmış kalır. *Yalnızca eşlemeleri*
  (ve CAN hatlarını, eşlemelerinin önyükleyicilerini de gizli alanları olmadan) içe aktarma
  önizlemesinden geçer. Geri yükleme,
  `config.json`'un yeniden yüklenmesi gibi uygulanır (aşağıya bakın): değiştirmediği
  eşlemeler istemcileriyle çalışmayı sürdürür, yönetim arayüzü TLS ayarı hemen kullanılır
  (yüklenemeyen dosyalar geri yüklemeyi reddettirir), yönetim arayüzü adresi bir sonraki
  açılışta geçerli olur. Geri yükleme de geri alınabilir; indirilen yedekte oturum anahtarı
  yer almaz. Liste her yedeğin
  hesaplarını gösterir ve korunanları işaretler; admin orada tek bir yedeği ya da hepsini
  silebilir (korunan birini değil: önce değişiklik geçmişinde *Korumayı kaldır*; *Tüm
  yedekleri sil* korunanları bırakır). Bir kullanıcıyı
  silmek, hesabı (parola hash'iyle) daha önce alınmış yedeklerde bırakır — hesaplarıyla
  birlikte geri yükleme onu geri getirir —, bu yüzden *Yedeklerden çıkar* artık olmayan bir
  hesabı onu içeren her yedekten çıkarır (yedeklerin geri kalanı olduğu gibi kalır). Hepsi
  denetim kaydına yazılır. Yedekler [değişiklik geçmişinin](change-history.md) sürümleridir;
  orada karşılaştırılır ve birinden bir eşleme ya da CAN hattı geri yüklenir (operatörler
  de, gizli bilgiler olmadan); `config.json`'un yeniden yüklenmesi uyguladığı dosyayı da
  oraya saklar. `backups/authors.json` her yedeği kimin yazdığını (hesap, yol, adres, zaman)
  değişiklik geçmişi için not eder; bir kayıt yedeğiyle birlikte gider (silinince ya da
  *Saklama süresi* ile budanınca), *Yedeklerden çıkar* bir hesabın kayıtlarını da çıkarır,
  3.6.0'dan önceki bir sürüm dosyayı olduğu gibi bırakır ([kişisel veriler](../PRIVACY.md)).
  `backups/kept.json` kalıcı olarak korunan sürümleri (not, onları kimin ne zaman koruduğu)
  sayar; 3.9.0'dan önceki bir sürüm dosyayı olduğu gibi bırakır.
- `all.log` — global etkinlik (boyutla döner): `/status`, `/health`, `/ports`, `/metrics` ve
  `/openapi.json`'ın ve CAN hatlarının (`/can/buses` ile bir hattın betiklerce sorgulanan canlı
  durumu: `status`, `ids`, `frames`, `periodic`, `signals`, `jobs`, `captures` ve benzerleri)
  başarılı sorguları dışında her REST API isteği de, token'ın adıyla;
  web sunucusunun ve diğer kütüphanelerin uyarı ve hataları da (yönetim arayüzünün
  kullanamadığı bir adres, çözemediği bir istek, başarısız bir isteğin traceback'i; her mesaj
  dakikada en fazla bir kez). Windows'ta başka bir program onu açık tuttuğu için
  döndürülemezse yazmaya devam edilir ve sonra döndürülür, eski dosyaları korunur. Windows
  servisi ayrıca `service.log`'a (Python'un kendi bildirdikleri, ör. bir çökme; önceki
  açılışınki `service.log.1` olarak kalır) yazar ve bir hatayla durduğunda Uygulama olay
  günlüğüne bir kayıt ekler;
  `audit.log` — girişler ve başarısız girişler, config değişiklikleri, konsol / hex görünümü
  açılışları, cihaza yazan konsollar, trace indirmeleri, eşleme ve denetim kaydı dışa
  aktarmaları ve reddedilen REST API token'ları: kim/nereden/ne (döner). Ayarlar → *Denetim
  kaydı*'nda aranabilir (panodaki gibi büyük/küçük harfe ve aksanlara bakılmaz), CSV (UTF-8,
  virgüllü, betikler için) ya da *Excel için CSV* (sekmeli UTF-16: bölge ayarları ne olursa
  olsun Excel'de çift tıklayınca Türkçe harfler ve sütunlar bozulmadan açılır) olarak
  indirilebilir. `all.log`'un her satırı stdout'a da
  yazılır; systemd'nin journal'ı ya da Docker'ın container log'u bunları kendi saklama
  süreleriyle tutar. `SER2NETWEB_LOG_STDOUT=off` satırları yalnızca `all.log`'da tutar.
  `all.log` her web arayüzü sayfası ve değişikliği için istemcinin IP adresiyle bir satır
  yazar: Ayarlar → *Denetim kaydı* → *all.log'daki web arayüzü istekleri* yalnızca
  değişiklikleri ve reddedilen istekleri ya da hiçbirini yazdırabilir (girişler ve denetim
  kayıtları her durumda yazılır).
- **Saklama süresi.** Varsayılan olarak log'lar, kayıtlar ne kadar eski olursa olsun yalnızca
  boyut sınırlarına göre tutulur (all.log 10 MB × 6 dosya, audit.log 5 MB × 2, en yeni 50
  yedek; eşleme log'u 15 gün). Log'larda IP adresleri, kullanıcı adları ve ham seri veri
  bulunduğundan Ayarlar → *Saklama süresi*'nden (adminler) bir süre belirlenebilir: o zaman
  all.log ve audit.log, ilk kayıtları bu gün sayısının beşte biri kadar eskiyince yeni bir
  dosyaya geçer ve ilk kaydı daha eski olan dosyayı siler — bundan eski hiçbir kayıt
  kalmaz, boyutlar izin verdikçe sürenin en az beşte dördü kalır (audit.log o zaman en fazla
  6 dosya tutar) — eşleme log'ları 15 günlerinin en fazla bu kadarını tutar ve daha eski bir
  zamanla adlandırılmış yapılandırma yedekleri silinir, en yeni 5 yedek ve [Değişiklik
  geçmişi](change-history.md)'nde korunan sürümler hiçbir zaman.
  Süre kaydedilince hemen (eşleme log'ları bir sonraki saatlik kontrolde), sonra her saat
  kontrol edilir; ser2netweb çalışırken ileri alınan bir saat hiçbir şeyi
  erken sildirmez (yaşlar açılıştaki saatle çalışılan süreden hesaplanır). 2.9 öncesinden
  bir yedeği geri yüklemek süreyi 0'a (kapalı) döndürür. Her log satırının standart
  çıktıdaki kopyasını onu toplayan tutar: Docker'da `docker-compose.yml`'deki `logging:`
  seçenekleri (ya da `local` sürücüsü), systemd günlüğünde `/etc/systemd/journald.conf`
  içindeki `MaxRetentionSec=` / `SystemMaxUse=` bunu sınırlar.
- `logs/<id>.log` — eşleme başına günlük, Geçmiş panelinin **Günlük** sekmesi (saatlik
  bakım: 15 günden eski satırlar silinir, ama Günlük sekmesinin gösterdiği son 1000 satır
  hiçbir zaman; böylece ileri atlayan bir saat
  ya da düzeltilen bir tarih log'u boşaltmaz. Ayarlar → *Saklama süresi*'nde daha kısa bir
  süre belirlenmişse, kaç satır kalırsa kalsın bundan eskisi tutulmaz. 100 MB'ı aşan log
  90 MB'a kısaltılır).
- `traces/<id>-<ad>` — eşlemenin trafik kaydı (trace). Trace dosyaları **yalnızca burada**
  tutulur; boyut sınırına gelince döner (varsayılan 10 MB × 3 eski dosya). v2.7'deki tam
  yollar dosya adına indirgenir ve açılışta log'a yazılır. Yazılamayan bir trace (klasör
  silinmiş, disk dolu, dosya tanıtıcısı kalmamış) durmak yerine bekler: panodaki satır ve
  Dosyaya kayıt sekmesi nedenini gösterir, ser2netweb birkaç saniyede bir yeniden dener (klasörü de
  yeniden oluşturur) ve trace sonra kaç baytın eksik olduğunu yazar. Trace, disk dolmadan
  önce de bekler: veri klasörünün diskinde 256 MB'tan az boş yer kaldığında (daha büyük bir
  diskte diskin %5'i, en fazla 1 GB; her yeni dosyada ve her 8 MB yazıldığında bakılır).
  Bunun %10 fazlası boşalınca kendiliğinden devam eder. *Saklanan eski trace dosyası
  sayısı* düşürülünce fazladan kalan döndürülmüş dosyalar trace başlarken silinir.
  Trace'ler iki yöndeki ham trafiği, kişisel veriler ve cihaza yazılan parolalar dahil,
  olduğu gibi tutar: artık
  gerekmediklerinde Geçmiş → Dosyaya kayıt sekmesinden silin (yazılmakta olan dosya bir sonraki trafikle
  yeniden başlar) ya da Ayarlar → *Saklama süresi* ile belli bir gün sayısı boyunca
  yazılmayanların silinmesini sağlayın (varsayılan olarak kapalı; her saat kontrol edilir;
  aynı panel diskteki boş yeri ve trace'lerin ne zaman beklediğini gösterir, `/metrics`'te
  `ser2net_data_free_bytes` var, *veri diski neredeyse dolu* bildirimi de haber verebilir;
  bir eşlemenin sürekli yazdığı dosya o kadar gün önceki trafiği tuttuğunda yeni bir dosyaya
  geçer, böylece o da son yazılmasından o kadar gün sonra silinir).
  Bir eşleme silinince trace'leri de silinir; değiştirerek içe aktarma (replace) ya da geri yüklemeyle kaldırılan
  eşlemelerinkiler sonraki açılışa kadar kalır (geri alınan bir geri yükleme onları bulur),
  açılış onları siler ve kaç dosya olduğunu log'a yazar.
- `can/<hat kimliği>/`, `logs/can/<hat kimliği>.log`, `traces/can/` — bir CAN hattının kendi
  dosyaları, günlüğü (bir eşlemeninki gibi kırpılır; hat sayfasının **Günlük** sekmesi son
  1000 satırını gösterir) ve trace'leri. Yalnızca bir CAN hattı
  kurulunca oluşurlar; artık olmayan bir hattınkileri sonraki açılış siler ve log'a yazar.
- `tls/` — self-signed üretilirse sertifika/anahtar ve tarayıcıdan yüklenen TLS dosyaları
  (`uploaded-<hash>-cert.pem`, `-key.pem`, `-ca.pem`; göreli `tls/uploaded-…` yollarıyla
  ayarlanır). Göreli bir TLS yolu (yönetim arayüzü,
  bir eşleme ya da onun MQTT bağlantısı: sertifika, anahtar, CA dosyaları; LDAP CA dosyası
  değil) veri klasöründeki bir dosyadır, örneğin
  `tls/cert.pem`; böylece veri klasörü taşınınca da çalışır. Taşımadan ya da başka bir
  makinede geri yüklemeden sonra (yerelden Docker `/data`'ya, başka bir `--data-dir`,
  başka bir host'tan yedek) artık orada olmayan ve bir `tls` klasörünü gösteren mutlak bir
  yol bu veri klasörünün `tls/` klasöründen alınır (açılışta loglanır, config.json yeni
  yolla kaydedilir); taşımadan önceki yedekler ve içe aktarmalar da aynı şekilde ele alınır.
- `setup-code.txt` — ilk kurulumun bir host adıyla yapılması için tek kullanımlık kod; yalnızca
  ilk admin hesabı oluşana kadar durur.
- `cert-notices.json` — hangi *TLS sertifikasının süresi dolmak üzere* bildirimlerinin
  gönderildiği (sertifika dosyası başına: bitiş tarihi ve eşik); böylece yeniden başlatma
  bunları tekrar göndermez. Silinirse bir kez daha gönderilirler.
- `update-state.json` — güncelleme kontrolünün dosyası: sonraki kontrolün zamanı, sonuncusunun
  bulduğu, GitHub'ın ETag'i ve sürümün manifestosu ile `SHA256SUMS`'u, *Yeni ser2netweb
  sürümü* bildiriminin gönderildiği sürümler, en son çalışan sürüm, kurulumu başarısız olan
  sürümler, son kurulumun nasıl bittiği, *Otomatik* mod için bir adminin onayı, döngüsünün
  en son çalıştığı pencere ve son denemesi, güncelleme halkaları için de erken halka
  düğümlerinin son yanıtları ve sürüm başına ne zaman bulunduğu, bir erken halka düğümünün onu
  ilk ne zaman iyi çalıştırdığı ve hangilerinde başarısız olduğu (*Güncelleme halkaları*).
  Yalnızca güncellemeler açıkken ya da komut satırından yapılan bir güncellemeden sonra
  yazılır (bkz. [*Güncellemeler*](updates.md)). Silinirse sonraki kontrol, sonraki açılıştan 15 ila 45
  dakika sonra yapılır.
- `history/` — her eşlemenin ve CAN hattının trafik geçmişi (3.6.0,
  [Trafik geçmişi](traffic-history.md)): hat başına bir klasör (`m-<eşleme kimliği>`,
  `c-<hat kimliği>`), içinde segmentleri (`00000001.s2h`, ...) ve `manifest.json`; hattın
  boyutuna kadar tutulur; silinmiş bir hattınki bir admin silene kadar; bir admin panodaki
  bildirimi okuduğunda `notice.json`; her hattın zincir başı saatte bir `anchors.log`'da
  (kendi başına bir hash zinciri, bkz. *Hash zinciri*); her arşiv hedefinin her hattan neyi aldığı (kaldığı yer,
  [Arşiv hedefleri](archives.md)) `archive.json`'da, her hedefin kaçırdığı kayıtlar (bir
  kez sayılır) `archive-missed.json`'da, onlardan biri için bir dosya
  hazırlanırken `.archive-tmp/`. Veri klasörünün geri kalanı gibi ser2netweb'in hesabına
  özeldir.
- `updates/` — ser2netweb'in kendisinin kurduğu bir sürüm: `staged/<sürüm>/` içinde sürümün bu
  kuruluma ait dosyası, `update-manifest.json`, `SHA256SUMS` ve `staged.json` (neyin
  doğrulandığı, doğrulanamayan bir sürümü kimin onayladığı) bulunur; bir kurulum sürerken
  ayrıca süreçlerinin birbirine verdiği küçük dosyalar (`request.json`, `pending.json`,
  `result.json`, `outcome.json`) ve iki güncellemeyi birbirinden ayıran `update.lock`.
  İndirilmiş tek bir sürüm tutulur; o ve devir dosyaları güncelleme bitince silinir. Şunlar da
  buradadır: `previous/`, bir pip / pipx güncellemesinden önceki sürümün wheel'i ([geri dönüş
  yolu](updates.md)); `rollout.json`, kümeye yapılan son dağıtım; `relay/<sürüm>/`, kümenin
  diğer düğümleri için tutulan dosyalar; Windows'ta `update.log`, servis güncellemesinin
  adımları. Güncelleme yokken silinirse sürüm, kurulurken yeniden indirilir; ama `previous/`
  bir sonraki güncellemeye kadar yeniden oluşmaz: o olmadan pip'in geri döneceği saklanmış bir
  sürüm kalmaz.
- `jobs/` — konsolun biten işleri (komutlar, diziler, dosya aktarımları): her iş için durumu
  ve sonucu (`<bitiş>-<kimlik>.json`) ile dökümü (`<bitiş>-<kimlik>.transcript.gz`); son 500
  iş ya da 200 MB, en eskiler önce silinir; bir iş çalışırken `running-<kimlik>.json` (geride
  kalan biri sonraki açılışta *yarıda kaldı* olarak listelenir). Elle silinirse işler listeden
  gider.
- `transfers/` — konsoldan bir XMODEM / YMODEM aktarımı için yüklenen dosya, gönderilene
  kadar (sonra, ve her açılışta silinir).
- `bootenv/<eşleme kimliği>/` — [Önyükleyici ortamı](bootloader.md)'nın bir eşlemenin
  kartından aldığı anlık görüntüler (eşleme başına son 100; 3.6.0).
- `config.json`'daki `console_library` (3.6.0) konsolun kayıtlı komutlarını ve dizilerini
  tutar: `shared`, `mappings` (eşleme kimliğine göre) ve `users` (hesaba göre); her biri REST
  API'nin gösterdiği gibi öğelerden oluşan bir liste
  ([Konsol komutları ve diziler](console.md)).
- `config.json`'daki [asistan token'ı](ai-lab.md) anahtarları (3.14.0); her biri yalnızca
  varsayılanından farklıysa yazılır: `assistant_tokens` (her birinin adı, SHA-256'sı, hatları,
  hakları, bitişleri, hesabı ve hangi REST API token'ıyla oluşturulduğu), `assistant_tokens_enabled`
  (`false`: hiçbiri oluşturulamaz ve kullanılamaz), `assistant_token_idle_days` (30: LDAP ya da SSO
  hesabınınkiler, o kadar gün oturum açılmazsa beklemeye geçer; `0`: hiçbir zaman),
  `assistants_paused` (`true`: hepsi duraklatılmış) ve `assistants_kept_off` (onlara kapalı hatlar,
  her biri 1970'ten beri saniye olarak bitiş zamanıyla; `0`: biri yeniden açana kadar): `{"m-<eşleme kimliği>": 1798300800, "c-<CAN hattı kimliği>": 0}`. Buraya elle, kullanılabilir
  bir zaman verilmeden yazılan hat, biri yeniden açana kadar kapalı kalır; günlüğe bir not düşer.
  `personal_token_idle_days` (`0`: hiçbir zaman) hesapların kendi erişim token'ları için aynı gün
  sayısıdır. Silinen bir hat asistan token'larından çıkar; bir yedekten ya da değişiklik geçmişinden
  geri gelince onu yeniden işaretleyin.
- `ha-discovery.json` (3.13.0) — eşlemelerin Home Assistant'a tanıttıkları, broker'a ve
  eşlemeye göre; artık istenmeyenler oradan geri alınsın diye. Silinirse bu arada kaldırılan bir
  nokta Home Assistant'ta kalır.
- `sparkplug-bdseq.json` — her Sparkplug B edge node'unun (grup/düğüm) son oturumunun
  `bdSeq`'i; yeniden başlatmadan sonra numara buradan devam eder. Silinirse sonraki
  açılış 0'dan başlar.
- `sign-ins.json` (3.14.0) — her hesabın son girişi; `audit.log` döndürüldükten sonra da
  bilinsin diye. Silinirse `audit.log`'dakilerden yeniden oluşur. İkisinin de kapsamadığı bir
  süre için (eski bir sürüm bir günden uzun çalıştı ve `audit.log` döndürüldü) hiçbir LDAP ya da
  SSO hesabı kullanılmıyor sayılmaz: girişsiz günler ilk kayıttan itibaren sayılır. Saat bir ara
  ileri gittiyse o sırada yazılan, şimdiden sonraki zamanlar dikkate alınmaz.
- `hang.log` (ve `hang.log.1`) — event loop watchdog'u ser2netweb'i sonlandırdığında bütün
  thread'lerin stack'i (bkz. [Servis olarak çalıştırma](service.md)); `service.log` (ve `.1`) — Windows
  servisinin kendi log'u (yukarıda, `all.log` ile).
- `ser2net.lock` — ser2netweb çalışırken tutulur, böylece ikinci bir ser2netweb aynı veri dizinini
  kullanamaz; `admin-requests/` — `--set-password`, `--sign-out-all` ve `--reload`'un
  isteklerini çalışan ser2netweb'e bıraktığı yer (aşağıya bakın).

**Gizli değerler:** `config.json` LDAP bind parolasını, OIDC client secret'ı, SMTP
parolasını, Microsoft 365 uygulamasının client secret'ını, webhook URL'sini (çoğu zaman içinde bir token vardır), her eşlemenin MQTT broker
parolasını ve MQTT istemci anahtarı parolasını, CAN hatlarınınkileri (`can_buses[].mqtt`), TLS anahtar parolalarını (bir eşlemenin ve
yönetim arayüzünün), cluster
anahtarını (tüm düğümlerin eşlemelerini okumaya ve değiştirmeye yeter) ve oturum anahtarı
`secret_key`'i (aynı dosyadaki hesaplarla birlikte geçerli bir oturum üretmeye yeter),
iki adımlı giriş kullanan her hesabın anahtarını, trafik geçmişinin arşiv hedeflerinin kimlik
bilgilerini (`history.archive`), kartların otomatik açılışı durduran metinlerini, Linux
parolalarını ve sıfırlama webhook'larını (`bootenv.boards.<id>.credentials`) ve *Filo güncellemeleri*'nin uzak
düğümlerinin REST API token'larını (`fleet.nodes[].token`: bu düğüm onları gönderir) açık
metin olarak tutar. Yerel parolalar scrypt hash'i, bu düğümün kendi REST API token'ları da,
asistan token'larıyla birlikte, yalnızca hash'leri olarak saklanır. `backups/` aynı dosyanın önceki
kopyalarını tutar (indirilen bir yedekte oturum anahtarı yoktur), eşleme dışa aktarımı da MQTT
parolalarını ve MQTT ile TLS anahtar parolalarını içerir. Bu
makinede bunları yalnızca ser2netweb'in çalıştığı hesap okuyabilir; her kopyayı — kopyalanan bir
veri klasörünü ya da Docker volume'unu, bir disk ya da VM imajını, indirilen bir yedeği, bir
dışa aktarımı — bir parola kasası gibi koruyun. Böyle bir kopya sızarsa neyin değiştirileceği
[SECURITY.md](../../../SECURITY.md)'de (*Saklanan gizli değerler*) yazar.

**Kişisel veriler:** hesap adları (LDAP ya da SSO adı çoğu zaman bir e-posta adresidir), IP
adresleri, girişler ve başarısız girişler `config.json`, `backups/`, `all.log*` (ve onun
journal'daki ya da Docker log'undaki stdout kopyası), `audit.log*` ve `logs/` içinde
kaydedilir. Bildirimler, LDAP, SSO, MQTT ve cluster yalnızca siz kurduğunuzda host dışına
veri gönderir; telemetri yoktur. **[docs/tr/PRIVACY.md](../PRIVACY.md)** neyin nerede ve ne
kadar süre tutulduğunu, kimin görebildiğini, daha az tutan ayarları ve bir erişim talebinin
nasıl yanıtlanacağını, bir kişinin ya da tüm kurulumun nasıl silineceğini anlatır.

`all.log`, stdout, `logs/<id>.log` ve `audit.log`'daki (görüntüleyicisi ve CSV'si dahil)
**saatler** sunucunun yerel saatidir ve UTC farkını da içerir: `2026-11-06 12:00:00+03:00`.
Böylece yaz saati bitince tekrarlanan saat birbirine karışmaz, bir container'ın UTC satırları
da yerel saat sanılmaz. 2.9'dan önce yazılan satırlarda bu fark yoktur; ilk 19 karakter
aynı kaldığından aynı dosyadaki eski ve yeni satırlar (eski sürümlerde de) aynı şekilde
okunur. Trace dosyalarındaki satırlar `YYYY-MM-DD HH:MM:SS` biçiminde, sunucunun yerel
saatiyle kalır (paneller saat dilimini gösterir); yedekler UTC ile adlandırılır, canlı hex
görünümü ise sunucunun zamanlarını tarayıcının saat diliminde gösterir ve hangi dilim
olduğunu yazar. Eski biçimi
düzenli ifadeyle yakalayan bir log toplayıcının saniyeden sonraki isteğe bağlı farkı
(`[+-]HH:MM`) da kabul etmesi gerekir. Docker'da `TZ` verilmedikçe saat dilimi UTC'dir
([`docs/tr/DOCKER.md`](../DOCKER.md)).

Eşleme ID'leri (yukarıdaki `<id>`; REST API'de de kullanılır) 1–64 harf, rakam ya da `_`
içerir ve bir Windows aygıt adı (`con`, `nul`, `com1`, `lpt1` …) olamaz; yeni eşlemeler 12
hex haneli bir ID alır. Başka biçimdeki bir ID (elle düzenlenmiş
ya da içe aktarılmış) config yüklenirken ya da dosya içe aktarılırken değiştirilir; açılış
logu ya da içe aktarma önizlemesi bunu belirtir.

**ser2netweb çalışırken `config.json`'u değiştirmek:** ser2netweb dosyayı açılışta okur, sonra
bellekteki kopyasıyla çalışır. Elle ya da bir araçla (Ansible, kopyalanan bir dosya) yapılan
bir düzenlemeden sonra dosyayı yeniden okutun — yeniden başlatma gerekmez:
`systemctl reload ser2netweb` (bir örnek: `systemctl reload ser2netweb@<ad>`; üç unit'te de
`ExecReload` var) ya da `kill -HUP <pid>` (SIGHUP, Linux/macOS; `docker kill -s HUP ser2netweb`),
aynı `--data-dir` ile `ser2netweb --reload` (binary'nin unit'i için `/var/lib/ser2netweb`, bir örnek
için `/var/lib/ser2netweb/<ad>`; her platformda, Windows servisi ve konteyner için de) ya da Ayarlar → *Yapılandırma yedekleri* →
*config.json'u yeniden yükle*. Dosya bir düzenleme gibi denetlenir: okunamıyor ya da
doğrulanmıyorsa (değişen bir eşlemede yanlış tipte bir değer, aynı portu kullanan iki eşleme,
hiç kullanıcı hesabı olmaması, yüklenemeyen bir TLS çifti, kullanılamayan MQTT TLS dosyaları,
aynı broker'da etkin başka bir eşlemenin kullandığı bir MQTT client ID'si, komut topic'i ya da
Sparkplug B düğümü) hiçbir şey değişmez ve nedeni `all.log`'a yazılır. Diğer değerler açılıştaki
gibi okunur: sayı yerine yazılmış metin dönüştürülür, kullanılamayan bir değer varsayılanını
alır, `all.log`'da bir yükleme notuyla (bkz. REST API: *Bir değer metin olarak da
gönderilebilir*). Aksi halde parça parça uygulanır: ayarları değişmeyen bir eşleme
istemcileriyle çalışmayı sürdürür (çalışması gerekip çalışmayan başlatılır), değişen yeniden
başlar, kaldırılan durur, yeni olan başlar; küme yalnızca ayarları değiştiyse yeniden başlar.
Yönetim arayüzünün ve değişmeyen TLS eşlemelerinin sertifika dosyaları yeni bağlantılar için
yeniden okunur (yenilenen bir sertifika: örn. certbot'un
`--deploy-hook "systemctl reload ser2netweb"` seçeneği; yeniden yüklenmezse eskisi
kullanılmaya devam eder, günlük sertifika denetimi bunu loglar ve *TLS sertifikasının süresi
dolmak üzere* bildirimiyle gönderir). Yönetim arayüzünün adresi ancak bir
sonraki açılışta geçerli olur (log, yanıt ve Ayarlar bunu söyler); `--data-dir` / `--config`
ve ortam değişkenleri de öyle. Terminalde, terminal kapanınca gelen SIGHUP ser2netweb'i yine
(düzgünce) kapatır. Log satırı ve denetim kaydı (`config_reload`) neyin değiştiğini söyler;
uygulanan dosya `backups/`'ta, [değişiklik geçmişinin](change-history.md) bir sürümü olarak
saklanır.
Yeniden yüklenmeyen bir düzenleme birkaç saniye içinde fark edilir (`all.log`'da bir WARNING,
Ayarlar'da bir uyarı). Bu arada kaydedilen bir değişiklik — arayüzde, varsayılan olarak
kaydetme, bir LDAP/OIDC girişi — reddedilmez, ama kullanılan yapılandırmayı yazar: düzenlenen
dosya önce `backups/`'a alınır; `all.log`, denetim kaydı (`config_outside_edit_replaced`) ve
Ayarlar o yedeğin adını, geri yükleme bağlantısıyla birlikte verir. (ser2netweb'in çalıştığı
hesabın okuyamadığı, örneğin root'un koyduğu düzenlenmiş bir dosya
`backups/outside-edit-<UTC zamanı>.json` adıyla taşınır; adını `all.log` verir. Listedeki
yedeklerden biri değildir: o hesabın okuyabileceği biçimde yeniden `config.json` yapın ve
yeniden yükleyin.) Bu yüzden başka bir şey kaydetmeden önce yeniden yükleyin.

**Sıfırdan başlamak:** ser2netweb'i durdurun, sonra veri dizinini (ya da içindeki her şeyi)
silin; üretilmiş sertifikayı yeniden kullanmak için `tls/`'i bırakın. Yalnızca `config.json`'u
silmek hesapları, ayarları ve eşlemeleri sıfırlar, ama `audit.log` (ve döndürülmüş kopyaları),
dönmüş `all.log.1`–`.5` ve `backups/` kalır (artık olmayan eşlemelerin log'ları ve
trace'leri bir sonraki açılışta silinir); ilk kurulumu sonra kim tamamlarsa o denetim kaydını — önceki kullanıcıların
adlarını, adreslerini ve başarısız girişlerini — ve önceki hesapları ve gizli değerleri
içeren o yedekleri Ayarlar'da görür. Bunu ser2netweb çalışırken yapmayın: bir sonraki kayıt,
bellekteki yapılandırmayı hesaplarla birlikte `config.json`'a geri yazar. Veri dizini
dışındaki kopyalar da kalır: journal (`journalctl -u ser2netweb`), Docker'ın container log'u
(`docker compose down -v` onu `/data` volume'uyla birlikte siler, bkz.
[docs/tr/DOCKER.md](../DOCKER.md)) ve bildirimlerin gönderdiği mesajlar. Parola unutulduysa
bunun yerine `--set-password` kullanın (bkz. [Güvenlik](security.md)): başka hiçbir şey kaybolmaz.
`admin-requests/` yalnızca komut satırından gelen bir isteği, çalışan örnek alana kadar tutar.

**Eski bir sürüme dönmek:** önce servisi durdurup veri klasörünü kopyalayın. Bir sürüm,
bilmediği ayarları ilk kaydında atar — 2.7.x bunu Docker'da hemen yapar (`SER2NETWEB_BIND_IP`
ile her açılışta kaydeder) — ve 2.7.x yedek tutmaz; Modbus coil / discrete input
noktalarını (fn 1/2) da reddeder, bu yüzden bunları içeren bir config orada açılmaz.
2.9.0'dan beri en yeni yedek her zaman güncel `config.json`'dur; böylece eski bir sürüm onu
değiştirdikten sonra da yeni dosya `backups/`'ta durur: yeniden yükselttikten sonra Ayarlar →
*Yapılandırma yedekleri*'nden geri yükleyin. Daha yeni bir sürümün yazdığı (`written_by`) ya
da bu sürümün bilmediği ayarları içeren bir `config.json`, açılışta ve o sayfada bildirilir.
3.5'ten 3.4'e ya da daha eskiye: güncelleme halkasının ayarları (`updates.ring`,
`ring_wait_days`), *Filo güncellemeleri*'nin uzak düğümleri (`fleet`) ve kapsamlı token'lar
(`scoped_api_tokens`) bilinmeyen olarak bildirilir ve ilk kayıtta dışarıda bırakılır; bu
token'lar orada çalışmaz olur. 3.6'dan 3.5'e ya da daha eskiye: konsolun kayıtlı komutları ve
dizileri (`console_library`) bilinmeyen olarak bildirilir ve ilk kayıtta dışarıda bırakılır
(yedek onları tutar). 3.8'den 3.7'ye: eşlemelerin önyükleyici ayarları (`bootenv.boards`) ilk
kayıtta dışarıda bırakılır ve 3.7 eskisi gibi profillerin kendi ayarlarıyla çalışır — 3.8'de
değiştirilenler orada yoktur ([Önyükleyici ortamı](bootloader.md) içinde *3.8.0'a
yükseltmek*). 3.9'dan 3.8'e ya da daha eskiye: Değişiklik geçmişi'nde korunan sürümlerin
işaretleri (`backups/kept.json`) yok sayılır; eski sürüm korunan bir sürümü de diğerleri gibi
budar (en yeni 50'nin ötesinde, *Saklama süresi* ile) ve *Tüm yedekleri sil* onu siler:
gerekenleri önce `backups/` dışına kopyalayın. Dosya olduğu gibi kalır: 3.9'a dönünce hâlâ
orada olan sürümlerin işaretleri yeniden geçerli olur. 3.13'ten 3.12'ye ya da daha eskiye: bir
eşlemenin konsoldaki önceki çıktısı, BREAK süresi ve hat eylemleri (`options.console_replay_kb`,
`break_ms`, `line_actions`) ilk kayıtta dışarıda kalır (konsol boş açılır, BREAK 0,25 sn sürer);
DTR / RTS adımı ya da kendi süresinde bir BREAK içeren kayıtlı bir dizi kitaplıkta kalır ama orada
çalıştırılamaz. 3.14'ten 3.13'e ya da daha eskiye: asistan token'ları ve çevresindeki ayarlar
(yukarıdaki `assistant_tokens` ve yanındaki anahtarlar) bilinmeyen olarak bildirilir ve ilk kayıtta
dışarıda bırakılır; bu token'lar orada çalışmaz, yedek onları tutar. Bu sürümün systemd unit'leriyle 2.9.0'dan önceki bir sürüm `systemctl reload`'da kapanır
(SIGHUP'ı durdurma sayardı) ve systemd onu durmuş bırakır: eski sürümün unit'ini geri koyun
ve böyle bir sürümün hiç yanıtlamadığı `notify.conf` drop-in'ini kaldırın.

**Bir kurulumu kopyalamak** (disk ya da VM imajı, kopyalanan veri klasörü ya da Docker
volume'u): `config.json` düğümün kimliğini tutar — cluster ID'sini (`instance_id`) ve
oturumları imzalayan anahtarı (`secret_key`). Kopyalar cluster'da birbirini gizler ve
birinde açılan oturum diğerinde de geçerli olur. İmajı almadan önce bu iki girdiyi
`config.json`'dan silin (bir sonraki açılışta yenileri üretilir). Zaten çalışan kopyalar
log'da, filo görünümünde ve Ayarlar → LAN cluster'da bildirilir; orada *Bu düğüme yeni bir
kimlik ver* kopyalardan birine yeni bir ID ve oturum anahtarı verir (o düğümde oturum açmış
herkesin oturumu kapanır).

**Oturum süresi:** Ayarlar → *Web arayüzü erişimi* → *Oturum süresi (dakika)* (varsayılan 8 saat).
Oturum sona erdiğinde pano eski durumları göstermeye devam etmek yerine bunu söyler (sayfayı
yeniden yüklemez, açık bir form değişikliklerini korur; kaydedilmemiş değişiklik varken
bağlantı girişi yeni sekmede açar) ve yeniden giriş yapınca bulunduğunuz sayfaya dönülür.
Bir işlemin ne yaptığı ya da neden başarısız olduğu (sunucunun verdiği nedenle) pencerenin
altında görünür; yenilemeleri başarısız olan ya da 20 saniye yanıt alamayan panel, bir hattın
Geçmiş sekmesi de, *güncel değil* diye işaretlenir. Eşleme
formu kaydedilmemiş değişiklikleri atmadan önce sorar. Konsolda **Shift+Tab** klavye odağını
konsoldan çıkarır (Tab cihaza gider).
**İçe aktarma:** önce önizleme gösterilir; *birleştir* (aynı adlı eşlemeleri güncelle,
yenileri ekle) ya da *Değiştir* seçilir. Daha eski bir sürümün dışa aktarımında
olmayan ayarlar (ör. 2.7'nin Modbus noktalarında `writable`, trace rotasyonu, Sparkplug B)
önizlemede adlarıyla gösterilir; birleştirmede mevcut değerlerini korur, *Değiştir*
ile varsayılanları alır. Bir eşlemenin içerik uyarıları da böyle korunur: dışa aktarma onları
yalnızca varsa yazar; birleştirerek kaldırmak için dosyaya `"content_rules": []` yaz. Dosyada
yalnızca `********` olarak duran bir parola (REST API'nin bir yanıtı) kayıtlı olanı korur.
2.7 betiklerinin tek adımlı içe aktarması (`step=preview` olmadan
gelen POST) JSON dosyasıyla yine bütün eşlemeleri değiştirir; klasik ser2net dosyası
yalnızca önizlemeyle alınır.
**Dışa aktarma** eşlemeleri UTF-8 bir JSON dosyası olarak verir (Türkçe adlar ve topic'ler
kaçışsız, `config.json` gibi); içe aktarma onu (ve eski sürümlerin kaçışlı dosyalarını) okur.
Bir yöneticinin dışa aktarması CAN hatlarını da MQTT parolalarıyla birlikte içerir; bir
operatörünkinde, içe aktarmasında olduğu gibi, bunlar yoktur.
**Önyükleyiciler eşlemeleriyle birlikte taşınır** (3.9.0): dışa aktarma, dışa aktarılan her
eşlemenin önyükleyici ayarlarını (eşleme → **Diğer** → **Düzenle** → **Önyükleyici**) ve varsayılan
ortamını, bunların adını verdiği profillerle birlikte de içerir; bunlar `config.json`'dakiyle
aynı biçimde bir `bootenv` anahtarındadır (`boards`, `mappings`, `profiles`; bir profil
yalnızca bir uygulamanın yazdıklarıyla: değişkenleri, parametreleri, yazma yöntemi, RAM
adresi, korunan ve geçici değişkenleri, saveenv, yeniden başlatma denetimi). Önyükleyicinin
gizli alanlarını — otomatik açılışı durduran metin, Linux oturum parolası, sıfırlama
webhook'larının URL'leri ve başlık satırı — asla içermez: bir kartın `credentials`'ı yalnızca
belirlenmiş olanlar için `********` der, fazlasını değil. Hiç önyükleyicisi olmayan bir düğüm
3.8'in verdiğini verir. Bir yöneticinin içe aktarması — böyle bir dışa aktarmanın, bir
`config.json`'un ya da bir yedeğin *Yalnızca eşlemeleri*'nin — onları içe aktarmanın her
eşlemeye verdiği id ile getirir (ada göre birleştirme mevcut id'yi korur). **Önyükleyicilerden
söz eden** bir dosya — `bootenv` bölümü olan bir dışa aktarma, 3.8.0 ya da sonrasının yazdığı
bir `config.json` ya da yedek — olduğu gibi alınır: eşlemelerinin her biri dosyanın onun için
içerdiği kartı ve varsayılan ortamı alır, içermediği yerde *yok* olur; [değişiklik
geçmişindeki](change-history.md) *O hâline geri yükle* de böyle yapar. Önyükleyicilerden
**hiç söz etmeyen** bir dosya — eski bir sürümün ya da önyükleyicisi olmayan eşlemelerin dışa
aktarması — her eşlemenin kendisininkini bırakır; 3.8.0'dan önce yazılmış bir `config.json`,
3.8.0'a yükseltmenin ondan yapacağı kartları getirir (yükseltmenin kart yapmadığı bir
eşlemede eşlemenin kendisininki kalır). Bu düğümün 3.8.0'dan önce yazılmış bir yedeği
(*Yalnızca eşlemeleri* ve bütün geri yükleme) değişiklik geçmişinin okuduğu gibi okunur:
yükseltmenin o zaman yaptığı kartlar, veri klasöründe şimdi bulunanlara göre değil o
yükseltmenin kendi kaydına göre gelir, diğerleri *yok* olur; o kayıt şu an okunamıyorsa geri
yükleme reddedilir (yeniden deneyin). Önizlemenin satırları hangisinin geçerli olduğunu
söyler. **Gizli alanlar asla dosyadan gelmez:** yerinde güncellenen bir eşleme kendi gizli
alanlarını korur, yeni bir eşlemede hiç yoktur — önizleme doldurulacakların adını verir ve
URL'leri olmayan bir webhook sıfırlaması, bir Kopya'nınki gibi *yok* olur. Dosyanın burada
kullanılamayan bir parçası (başka bir sürümün alanını taşıyan bir kart, o zaman adını verdiği
profile uymayan — onun parametresi olmayan bir değer, eşlemenin sonunda sahip olacağı kartın
öteki önyükleyici türü — ya da profili ikisinde de olmayan bir varsayılan ortam) nedeniyle
birlikte dışarıda bırakılır ve eşlemenin o parçası olduğu gibi kalır; gerisi gelir. Dosyanın
getirdiği bir profil, o adda bir profil yoksa ve içe aktarılan bir varsayılan ortam onun adını
veriyorsa eklenir (tutulabilecek 200 profile kadar); o adda bir profil, içeriği farklı olsa da
olduğu gibi kalır (satır bunu söyler) ve varsayılan ortamlar onu kullanır. Bu ayarlar hemen,
içe aktarmanın kendi kaydında kaydedilir (canlı ayar değildirler); bir operatörün içe
aktarması onları olduğu gibi bırakır ve önizlemesi bunu söyler. Önizleme her eşlemenin içe
aktarmadan sonraki önyükleyicisini (türünü ve varsayılan ortamının profilini) ve güncellediği
bir eşlemede neyin değiştiğini gösterir — yalnızca önyükleyicisi farklı olan bir eşleme
güncellenmiş sayılır; bu sürümün kabul etmediği bir kart düzenli ifadesi önizlemeye (ve bir
REST deneme çalıştırmasına) içe aktarmanın uygulanamayacağını söyletir. 3.9.0'dan önceki
sürümler de böyle bir dosyayı içe aktarır: `bootenv` anahtarını yok sayar, eşlemelerini ve
CAN hatlarını eskisi gibi alır.

---

**Sonraki:** [Lisans](license.md) · **İlgili:** [Komut satırı seçenekleri ve ortam değişkenleri](command-line.md) · [Değişiklik geçmişi](change-history.md) · [Kişisel veriler](../PRIVACY.md)
