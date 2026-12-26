---
title: "Değişiklik geçmişi: sürümleri karşılaştırma, geri yükleme"
description: "Kaydedilen her yapılandırma bir sürümdür: kim neyi ne zaman değiştirdi, iki sürümü karşılaştırın, bir eşlemeyi ya da CAN hattını canlı değişiklik olarak geri yükleyin."
---

**🌐 [Türkçe](change-history.md) · [English](../../user-guide/change-history.md)**

# Değişiklik geçmişi

Kaydedilen her yapılandırma bir sürümdür: kim neyi ne zaman değiştirdi, herhangi iki sürüm arasındaki farklar ve bir sürümden geri yüklenen eşleme ya da CAN hattı.

`config.json`'a kaydedilen her değişiklik dosyayı bir yapılandırma yedeği olarak saklar (en
yeni 50 tanesi; *Saklama süresi* ayarlıysa daha eskileri silinir, en yeni 5'i hiçbir zaman;
bunların yanında bir adminin koruduğu sürümler de kalır): her biri varsayılanların bir
**sürümüdür**. **Değişiklik geçmişi** (Ayarlar → *Değişiklik
geçmişi*, bir eşlemenin formu, bir CAN hattının sayfası) onları en yeniden eskiye listeler;
yanlarında **Canlı** (şu an çalışan, [canlı değişikliklerle](live-settings.md)
birlikte) ve **Varsayılan** (`config.json`'daki, yeniden başlatmanın çalıştıracağı) bulunur:

![Değişiklik geçmişi: sürümler, onları kimin yazdığı ve ikisi arasında neyin değiştiği](../../screenshots/tr/14-change-history.png)

- **Ne zaman, kim, ne:** her sürümün zamanı (UTC), onu yazan sürüm, bir önceki sürüme göre
  neyin değiştiği (eklenen, silinen ya da değişen her eşleme ve CAN hattı, her ayar bölümü)
  ve onu kimin yazdığı; bu, sürüm yazılırken not edilir (`backups/authors.json`): hesap ve
  yol — web arayüzü (isteğiyle), bir REST API token'ı (adı), başka bir küme düğümü (ve orada
  kimin işlem yaptığı), komut satırı, bir SIGHUP, ser2netweb'in kendisi (açılış, süresi dolan
  bir hesap) ya da ser2netweb dışında düzenlenen `config.json` (bir kaydetme onun yerine
  geçmeden önce saklanan). 3.6.0'dan önce yazılmış bir sürümün yazanı not edilmemiştir:
  onun yerine sürümle aynı saniyeler içinde yazılan denetim kayıtlarını gösterir
  (`mapping_save_default`, `config_backup_restore`, …; giriş, okuma ya da indirme değil).
  Canlı satırı, en yeni sürümden bu yana yapılan canlı değişikliklerin denetim kayıtlarını
  listeler. `config.json`'un yeniden
  yüklenmesi (SIGHUP, `--reload`, *config.json'u yeniden yükle*) uyguladığı dosyayı da bir
  sürüm olarak saklar. Zamanlı bir kaydın başlaması ve bitmesi, başka bir şey değişmediyse
  kendi sürümünü almaz (en yeni sürümü günceller; o sürüm zamanını ve yazanını korur). Elle
  `id`'siz yazılmış bir eşleme türünden, adından, seri port(lar)ından ve ağ portundan
  türetilen bir kimlik alır (bir CAN hattı adından ve adaptöründen; periyodik bir çerçeve
  ya da alarm kuralı içeriğinden): açılışta, yeniden yüklemede, geri yüklenen bir yedekte
  ve geçmişte aynıdır, diğer öğeler düzenlense ya da silinse de; böylece sürümleri aynı
  şekilde karşılaştırılır ve geri yüklenir; bu ayarlardan birini değiştirmek ona başka bir
  kimlik verir. Burada kaydedilen her değişiklik kimlikleri `config.json`'a yazar. Her
  sürümde neyin değiştiği bir kez, arka planda, kısa ömürlü ayrı bir süreçte hesaplanır:
  açılıştan hemen sonra büyük bir yapılandırmanın eski sürümleri birkaç saniye
  *Hesaplanıyor* gösterir. Bu düğümün kimliği
  (`instance_id`) ve oturum anahtarı ayar değildir, fark olarak hiç görünmez.
- **Farklar:** *Ne değişti* bir sürümü bir öncekiyle, *Canlıyla karşılaştır* şu an
  çalışanla karşılaştırır; herhangi iki sürüm de seçilebilir. Eşleme, CAN hattı ve ayar
  bölümü başına farklı olan her ayar iki değeriyle gösterilir (yalnızca bir sürümde olan bir
  eşleme ya da hat için yeni bir eşlemeninkinden farklı olan ayarları). Nesne listeleri
  kimlikleri, kullanıcı adları ya da adlarıyla eşleştirilir (`users[alice].role`,
  `pools[lab].port`), yoksa sırasıyla. Parola, gizli anahtar, anahtar, token, hash ya da
  webhook URL'si hiçbir zaman gösterilmez; ayarlıysa yalnızca `********`. Zamanlı bir kaydın
  bitiş zamanı bir ayar sayılmaz.
- **Bir eşlemenin önyükleyicisi** (3.9.0'dan beri): kart ayarları ve varsayılan ortamı
  ([Önyükleyici ortamı](bootloader.md)) burada, formunda olduğu gibi eşlemenin
  parçasıdır — her değişiklikleri gibi hemen kaydedilir, bu yüzden her değişiklik kendi
  başına bir sürümdür. Alanları eşlemenin altında `bootloader.type`,
  `bootloader.options.<seçenek>` (`bootloader.options.prompt`,
  `bootloader.options.reset.method`, `bootloader.options.autoboot.key`, …),
  `bootloader.custom.<şablon>`, `bootloader.credentials` (tüm gizli bilgileri — durdurma
  metni, Linux parolası, webhook'ların URL'leri ve başlığı — tek bir değer olarak; biri
  ayarlıysa `********`) ve `bootloader.default.profile`, `.mode`, `.ram_addr`,
  `.values.<ad>`, `.expect.<ad>` olarak listelenir; eklenen ya da silinen bir eşleme,
  önyükleyicisinin "yok"tan farklı olduğu yerleri sayar. Yalnızca bir eşlemenin
  önyükleyicisini değiştiren bir sürüm *“…” eşlemesi: önyükleyicisi değişti* gösterir ve o
  eşlemenin kendi geçmişinde (formundaki *Değişiklik geçmişi*) yer alır. O sırada yalnızca
  canlı olan (eklenmiş, henüz varsayılan olarak kaydedilmemiş) bir eşleme için ayarlanan
  kart, o eşlemenin altında, şimdiki adıyla gösterilir. **Önyükleyici profilleri** ayar
  bölümü (`bootenv`) profilleri ve sıfırlama kuyruğunu tutar (adminler). 3.8.0'dan önce
  yazılmış bir sürüm, 3.8.0 yükseltmesinin ondan yaptığı kart ayarlarıyla okunur:
  profillerinin ayarlarından, eşlemenin önyükleyicisi kullanılmışsa da U-Boot. Hangilerinin
  kullanıldığı: ondan sonra 3.8.0 ya da daha yeni bir sürümün yazdığı ilk sürüm
  yükseltmenin açılış kaydıysa (ser2netweb'in kendisinin açılışta yazdığı not edilmişse; bir
  geri dönüş ve yeni bir yükseltmeden sonra o yükseltmeninki), onun yerleşik ayarlı U-Boot
  verdikleri, bir de önyükleyicisi o ilk sürümden önceye tarihli bir iz (anlık görüntü, iş,
  güç açma isteği) bırakmış olanlar — kaydedecek bir şeyi olmayan bir yükseltme iz bırakmaz,
  böylece ondan sonraki ilk değişiklik olduğu gibi bir değişiklik olarak görünür; 3.8.0 ya da
  daha yeni hiçbir sürüm yoksa önyükleyicinin veri klasöründe bıraktıkları, 3.8.0'ın okuduğu
  gibi. Böylece yükseltme hiçbir kartı eklenmiş göstermez ve böyle bir sürümden geri
  yükleme bunları getirir. 3.8.0'dan önce yazılmış korunan bir sürüm, korunduğunda
  hangilerinin kullanıldığını işaretiyle birlikte not eder (`backups/kept.json`'da
  `upgrade_used`); böylece yükseltmenin kaydı budansa ya da silinse de aynı biçimde okunur,
  listelenir ve geri yüklenir.
- **Bir eşlemeyi ya da CAN hattını geri yüklemek:** *O hâline geri yükle* onu soldaki
  sürümdeki hâline döndürür. Bu her düzenleme gibi bir düzenlemedir: **canlıdır**
  (*Varsayılan olarak kaydet* yeniden başlatmadan sonra da korur), bir düzenleme gibi
  denetlenir (ser2netweb'in kendi portları, başka bir açık eşlemenin kullandığı seri port,
  MQTT istemci kimlikleri ve konuları, bir CAN hattının portları; reddedilirse hiçbir şey
  değişmez), hemen uygulanır ve denetim kaydına yazılır (`mapping_restore`,
  `can_bus_restore`; REST API'ninkiler başında `api_` ile). O zamandan beri silinmiş bir
  eşleme ya da hat yeni olarak, o sürümdeki komşusunun ardına geri gelir. Çalışıp
  çalışmadığı şu anki gibi kalır (başlatma ve durdurma, bir kaydın bitiş zamanı gibi
  canlıdır); geri gelen biri o sürümdeki gibi çalışır. **Gizli bilgiler, hesaplar ve
  token'lar bu yolla asla geri yüklenmez:** gizli alanlar (MQTT ve TLS anahtar parolaları)
  eski sürümden değil, mevcut eşlemeden ya da hattan — canlı olandan, yoksa varsayılandan
  (yalnızca canlıda silinmişse) — alınır, o da yalnızca sürüm aynı uç noktayı kullanıyorsa
  (MQTT broker'ının adresi, portu, kullanıcısı, TLS'i, ad denetimi ve CA dosyası; istemci
  anahtarı; TLS anahtar dosyası): başka bir broker'a bağlanan ya da onu daha az denetleyen
  bir sürümü geri yüklemek, mevcut parolayı oraya göndermek yerine parolayı boş bırakır. Geri
  yüklenen bir CAN hattı şu an göndermediği hiçbir şeyi kendiliğinden göndermez; buna
  yalnızca ayarlarına değil, hattın şu an ne yaptığına bakılarak karar verilir: şu an açık
  olan listen-only ve loopback açık kalır; sürümde açık olup hattın şu an tam öyle
  (aynı tanımlayıcı, veri ve aralıkla) göndermediği periyodik bir çerçeve (elle durdurulmuş
  biri ya da aynı kimlikli başka bir çerçeve) kapalı gelir — hat şu an kendi çerçevelerinden
  hiçbirini göndermiyorsa (durmuş, listen-only, gönderim kapalı), canlı ayarlarda tam öyle
  açık olan olduğu gibi kalır; rest-bus simülasyonunun hatla birlikte başlaması, simülasyon
  şu an çalışmıyorsa ve geri yükleme onu başlatacaksa kapalı gelir; gönderimin kendisi şu an
  kapalıysa kapalı kalır. Biri onları sayfasında yeniden başlatır; sayfa hangilerinin
  olduğunu geri yüklemeden önce ve sonra söyler (REST yanıtında `transmit_off`). Yeni olarak
  geri gelende boş kalırlar. Sayfa (geri
  yüklemeden önce ve sonra) ile REST yanıtı (`secrets_missing`: alan ve neden: `none` ya da
  farklı ayarlarla `endpoint`) doldurulması gereken alanları söyler. Bir CAN hattının artık saklanmayan veritabanı dosyaları dışarıda bırakılır
  (bildirim onları sayar). Bütün bir yapılandırmayı hesaplarıyla geri getirmek için Ayarlar
  → *Yapılandırma yedekleri*'ni kullan (adminler).
- **Bir sürümü korumak:** bir admin, satırındaki **Koru…** ile bir sürümü kalıcı olarak
  korur: tek satırlık, en fazla 200 karakterlik bir not (isteğe bağlı) ve *Bu sürümü koru*.
  Korunan bir sürüm ne 50 sürüm sınırıyla ne de *Saklama süresi* ile silinir ve ikisine de
  sayılmaz (yanında 50 başka sürüm, *Saklama süresi* ayarlıysa en yeni 5 başka sürüm de
  kalır); **Korumayı kaldır** ile koruması kaldırılana kadar Ayarlar → *Yapılandırma
  yedekleri* onu silmez (*Tüm yedekleri sil* onu bırakır); **Notu düzenle…** notunu
  değiştirir. En fazla 10 sürüm korunur: biri daha, başka birinin koruması kaldırılana kadar
  reddedilir. Not düz metindir: satır sonu, kontrol ya da biçim karakteri (bir bidi
  yön değiştirici ya da sıfır genişlikli boşluk gibi) içeremez. Liste onu notuyla birlikte
  *korunuyor* olarak işaretler — her rol için, izleyiciler de görür —; operatörler ve
  adminler onu kimin ne zaman koruduğunu da görür. Silinmiş bir hesabı yedeklerden çıkarmak
  (*Yedeklerden çıkar*; yalnızca korunan bir sürümün *koruyan* bilgisinde kalmış bir adı da
  sunar) sürümü korunur hâlde bırakır ve o hesabın adını koruyan bilgisinden çıkarır (not
  yazıldığı gibi kalır); en yeni sürüm korunduktan hemen sonra bir zamanlı yakalamanın başı
  ya da sonu, korunan sürümü güncellemek yerine kendi sürümünü yazar. İşaretler `backups/kept.json`'da
  saklanır (`{"<yedek>": {"note", "by", "time"}}`, `authors.json`'un yanında); korumak ve
  korumayı kaldırmak denetim kaydına yazılır (`config_version_keep`,
  `config_version_release`; REST API'ninkiler başında `api_` ile). Okunamayan bir
  `kept.json` (elle düzenlenip bozulmuş, izinleri yüzünden) asla "hiçbiri korunmuyor"
  sayılmaz: düzeltilene ya da kaldırılana kadar hiçbir yedek budanmaz ya da silinmez —
  `backups/` o zamana kadar her değişiklikle büyür —; korumak, korumayı kaldırmak ve
  *Yedeklerden çıkar* reddedilir, `all.log`'a bir WARNING yazılır, Değişiklik geçmişi
  sayfası ve Ayarlar → *Yapılandırma yedekleri* adminlere bildirir (REST API:
  `GET /config/versions` içinde `"kept_unreadable": true`). 3.8.0'dan önce yazılmış bir
  sürümü korumak, yükseltmenin önyükleyicileri nasıl kurduğunu da not eder (yukarıda
  3.8.0'dan önce yazılmış sürüm); yükseltmenin kaydı okunamadığı sürece reddedilir (yeniden
  dene; REST API: `409` `unreadable`). 3.9.0'dan önceki bir
  sürüm işaretleri yok sayar: korunan bir sürümü de diğerleri gibi budar ve siler
  ([Yapılandırma & durum dosyaları](configuration.md) içinde *Eski bir sürüme
  dönmek*).
- **Kim neyi görür:** her rol sayfayı açar. İzleyiciler sürümleri ve eşlemelerin, CAN
  hatlarının ve port havuzlarının hangi ayarlarının farklı olduğunu görür — web sayfasında
  değerler olmadan, çünkü bir eşlemenin formunu yalnızca operatörler açar; bir izleyici REST
  token'ı, bir eşlemeyi `GET` ile okuduğu gibi değerleri gizli bilgiler maskelenmiş olarak
  alır; operatörler ayrıca değerleri ve her sürümü kimin yazdığını
  (hesap, yol, zaman) görür ve eşlemeleri geri yükler; adminler diğer ayar bölümlerini de
  (hesaplar, token'lar, giriş, küme, bildirimler, güncellemeler: farkları, gizli bilgiler
  maskelenmiş; diğerleri yalnızca sayılarını görür), her yazanın isteğini ve adresini (ve
  denetim kayıtlarının ayrıntısını) görür ve CAN hatlarını geri yükler, çünkü hatların
  düzenlemeleri admin ister. Bir eşlemenin önyükleyicisi operatörlere ve adminlere
  gösterilir (gizli bilgiler maskelenmiş); izleyiciler ondan hiçbir şey görmez — ne
  alanlarını ne de yalnızca önyükleyicisi değiştiğinde eşlemeyi değişmiş olarak (ya da
  geçmişinde bir sürüm olarak).
- **Geri yükleme ve önyükleyici** (3.9.0'dan beri): bir **adminin** bir eşlemeyi *O hâline
  geri yükle*'mesi kart ayarlarını ve varsayılan ortamını da sürümdeki hâline döndürür
  (sürümde yoksa *yok* türü ve varsayılan ortamsız olarak da). Bu kısım eşlemeyle aynı
  değişiklikte hemen `config.json`'a kaydedilir (kaydetme başarısız olursa hiçbir şey
  değişmez) ve onunla birlikte denetim kaydına yazılır (`mapping_restore`: "…, its
  bootloader too (…; saved)"). **Gizli bilgileri asla sürümden alınmaz:** mevcut olanlar
  kalır; sürümde ayarlı olup şu an boş olanlar sayılır (eşleme → **Diğer** → **Düzenle** →
  **Önyükleyici**'de doldurulur); URL'leri şu an ayarlı olmayan bir webhook sıfırlaması
  *yok* olarak gelir. Kart ayarları ve varsayılan ortam **her biri kendi başına** geri
  gelir: bu sürümün kullanamadığı kart ayarları (daha yeni bir sürümünkiler) olduğu gibi
  kalır; varsayılan ortam formda kaydedilirken olduğu gibi denetlenir — değerleri profilinin
  şimdiki hâline, profilinin türü eşlemenin geri yüklemeden sonraki kartına göre — ve bu
  başarısız olursa olduğu gibi kalır, bildirim nedenini söyler. Artık var olmayan bir
  profili gösteren varsayılan ortam olduğu gibi geri gelir (onu kullanan bir iş bunu
  bildirir) ve bildirim onu adıyla söyler. Bir **operatörün** geri yüklemesi önyükleyiciyi
  olduğu gibi bırakır, çünkü onu yalnızca adminler değiştirir (bir adminin geri yüklemesi
  hiçbir şeyi değiştirmeyecekse sayfa bunu söyler); sayfa geri yüklemeden önce
  önyükleyiciye ne olacağını, sonra da ne olduğunu söyler.
- **REST API** (`features` içinde `change-history`): `GET /api/v1/config/versions`,
  `GET /api/v1/config/diff?from=<sürüm>&to=<sürüm>`, `POST /api/v1/config/restore`; bir
  sürümü korumak (`config-keep`): `PUT` / `DELETE /api/v1/config/versions/<yedek>/keep`
  ([REST API](rest-api.md)); önyükleyici kısmı: `change-history-bootloader`.

---

**Sonraki:** [Trafik içeriği uyarıları](content-alerts.md) · **İlgili:** [Canlı ve varsayılan ayarlar](live-settings.md) · [Yapılandırma & durum dosyaları](configuration.md)
