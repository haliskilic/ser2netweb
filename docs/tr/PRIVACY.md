**🌐 [Türkçe](PRIVACY.md) · [English](../PRIVACY.md)**

# ser2netweb'de kişisel veriler

Bu sayfa, ser2netweb'in bir kişiyi tanımlayabilecek hangi verileri sakladığını ve gönderdiğini,
ne kadar tuttuğunu, kimin okuyabildiğini ve bunu değiştiren ayarları listeler. Yazılımla
ilgili olguları anlatır; bir kurulumun bir yasaya (KVKK, GDPR ya da başka) uyup uymadığı
nasıl kullanıldığına bağlıdır ve buna onu çalıştıran kuruluş karar verir. Buradaki hiçbir şey
hukuki tavsiye değildir.

## Neler, ne kadar süre saklanır

ser2netweb'in yazdığı her şey veri dizinindedir (varsayılan `data/`; Docker: `/data`; systemd:
kaynak kurulumda `/opt/ser2netweb/data`, binary'de ve `.deb` / `.rpm` / AUR paketinde
`/var/lib/ser2netweb`, bir örnekte `/var/lib/ser2netweb/<ad>`; Homebrew:
`$(brew --prefix)/var/ser2netweb`; snap: `/var/snap/ser2netweb/common/data`; Windows servisi:
`C:\ProgramData\ser2netweb`, adlandırılmış bir servis `C:\ProgramData\ser2netweb\<ad>`; 2.9.x'e
kadar aynıları `ser2net` ile; pip / pipx kurulumunda kullanıcının veri klasörü,
`~/.local/share/ser2netweb`, `~/Library/Application Support/ser2netweb` ya da
`%LOCALAPPDATA%\ser2netweb`); tek istisna, servis bir hatayla durduğunda Windows Application
olay günlüğüne yazılan kayıttır. Dizini yalnızca ser2netweb'in çalıştığı hesap okuyabilir
(POSIX `0700`, dosyalar `0600`; Windows: sahip, SYSTEM ve Administrators). İçindeki hiçbir
şey şifrelenmez: gereken makinelerde tam disk şifrelemesi kullanın.

| Nerede | İçindeki kişisel veri | Saklama | Kim görebilir |
|---|---|---|---|
| `config.json` | hesaplar: kullanıcı adları (LDAP ya da SSO adı çoğu zaman bir e-posta adresi ya da UPN'dir), roller, yerel parola hash'leri (scrypt), bir SSO hesabının kimlik sağlayıcıdaki kimliği (`sub`), iki adımlı giriş kullanan bir hesabın anahtarı; LDAP bind DN; SMTP kullanıcı adı, gönderen adresi, bildirim e-posta alıcıları ve Telegram chat id; REST API token'larının ve asistan token'larının adları, ait oldukları hesapla; eşlemelerin istemci adres listeleri; *Filo güncellemeleri*'nin uzak düğümleri (adları, adresleri ve bu düğümün orada kullandığı REST API token'ları, açık metin olarak); her hesabın kendi kayıtlı konsol komutları ve dizileri (`console_library`), hesabın adıyla | değiştirilene kadar; bir hesabın kendi komutları hesap silinince gider | Ayarlar'da admin'ler (hash'ler gösterilmez, gizli değerler maskelenir); operator'lar eşlemeleri görür ve dışa aktarabilir |
| `backups/` | her değişikliğin yazdığı `config.json` ve önceki kopyaları; dolayısıyla sonradan silinen hesaplar da | en yeni 50 (sayıya göre: yoğun bir düğümde saatler, sakin birinde süresiz); Ayarlar → *Saklama süresi*'nde bir süre belirlenince daha eskileri silinir, en yeni 5 hiçbir zaman; bunların yanında bir adminin *Değişiklik geçmişi*'nde koruduğu en fazla 10 sürüm, korumaları kaldırılana kadar | admin'ler: Ayarlar → *Yapılandırma yedekleri* (her yedeğin hesaplarıyla liste, indirme, geri yükleme, silme); *Değişiklik geçmişi*'nde (parolalar, anahtarlar ve token'lar maskelenmiş): viewer ve üstü eşlemelerin, CAN hatlarının ve port havuzlarının farklarını (web sayfası viewer'lara hangi ayarların farklı olduğunu gösterir, değerlerini değil; bir viewer REST token'ı, bir eşlemeyi `GET` ile okuduğu gibi değerleri alır), admin'ler diğer ayar bölümlerini |
| `backups/authors.json` | her yedeği kimin yazdığı: hesap adı (bir REST API token'ının adı, bir küme düğümünün `cluster-peer:DÜĞÜM/KULLANICI`), yol (web arayüzü, REST API, küme, komut satırı, …), istemci IP adresi, istek (yöntem ve yol) ve zaman | yedeği kadar: bir kayıt, yedeği silinince ya da *Saklama süresi* ile budanınca gider | operator ve üstü: *Değişiklik geçmişi*'nde hesap, yol ve zaman; admin'ler IP adresini ve isteği de |
| `backups/kept.json` | bir adminin koruduğu sürümler: not (serbest metin), onu kimin koruduğu (hesap adı ya da bir REST API token'ının adı) ve ne zaman | sürümün koruması kaldırılana kadar (artık olmayan bir yedeğin kaydı, dosyanın bir sonraki değişikliğinde gider) | *Değişiklik geçmişi*'ni gören herkes: notu; operator ve üstü kimin ve ne zaman koruduğunu da |
| `all.log`, `all.log.1`–`.5` | girişler (hesap adı, rol, IP adresi), başarısız girişler (hesap adı ya da hesap olmayan bir ad için `(unknown user)` ve IP adresi), her web arayüzü isteği ve izleme sorguları dışında her REST API isteği için bir satır (IP adresi, yöntem, yol, durum; REST API'de token'ın adı da), istemci bağlanma ve kopmaları (IP adresi ve port; TLS istemci sertifikasının konusu), her denetim kaydının bir kopyası, LDAP / SSO retleri (ad) | 10 MB'ta döner, 5 eski dosya tutulur (yaklaşık 60 MB): bunun ne kadar süre olduğu trafiğe bağlıdır; Ayarlar → *Saklama süresi*'nde bir süre belirlenince (varsayılan kapalı) o kadar günden eski kayıt kalmaz | ser2netweb'in çalıştığı hesap (arayüzde gösterilmez) |
| `audit.log`, `audit.log.1` | girişlerin, çıkışların ve başarısız girişlerin (başarısız SSO girişleri ve yanlış iki adımlı giriş kodları da), başarısız parola değişikliklerinin, reddedilen küme isteklerinin, giriş yapmadığı için kaldırılan dizin hesaplarının, yapılandırma değişikliklerinin (bir LAN cluster düğümünün değişikliği `cluster-peer:DÜĞÜM/KULLANICI` olarak) (REST API üzerinden: hesap olarak token'ın adı), konsol / hex görünümü açılışlarının, cihaza yazan konsol oturumlarının (kaç bayt), trace ve yedek indirmelerinin, trace silmelerinin, yapılandırma ve denetim kaydı dışa aktarmalarının, token'ı yüzünden reddedilen REST API isteklerinin ve asistan token'larının yaptıklarının (3.14.0; bir token dakikada 60 kaydı geçerse kalanı için yalnızca hangi hatta neyi kaç kez yaptığı) zamanı, istemci IP adresi, hesabı, işlemi ve ayrıntısı | 5 MB'ta döner, 1 eski dosya tutulur; Ayarlar → *Saklama süresi*'nde bir süre belirlenince en fazla 5 eski dosya ve o kadar günden eski kayıt kalmaz | admin'ler: Ayarlar → *Denetim kaydı* (arama, kullanıcıya göre filtre, CSV) |
| `sign-ins.json` (3.14.0'dan beri) | her hesabın son girişi (adı ve zamanı) ve girişlerin ne zamandan ne zamana kadar kaydedildiği. Kullanılmayan bir LDAP ya da SSO hesabının token'larının ne zaman dinleneceği ve hesabın ne zaman kaldırılacağı (Ayarlar → *Kullanıcılar*) buna bakar, `audit.log` döndürülmüş olsa da | hesap durdukça | ser2netweb'i çalıştıran hesap (admin'ler zamanı Ayarlar → *Kullanıcılar*'da görür) |
| `logs/<id>.log` | bir eşlemenin olayları: istemci bağlanma ve kopmaları (IP adresi ve port; TLS istemci sertifikasının konusu), hatalar | 15 gün ya da 100 MB, saatte bir kırpılır (son 1000 satır kalır, boyutu aşan dosya 90 MB'a kısaltılır); Ayarlar → *Saklama süresi*'nde daha kısa bir süre belirlenince ondan eski satır kalmaz; eşlemeyle birlikte silinir | viewer ve üstü (eşlemenin Geçmiş → Günlük sekmesi) |
| `logs/can/<hat kimliği>.log` | bir CAN hattının olayları: başlatma ve durdurmalar, servislerinin istemcilerinin bağlanma ve kopmaları (IP adresi ve port), ödünç verme (ödünç verildiği hesap ve adres), hatalar | bir eşlemenin günlüğü gibi kırpılır; artık olmayan bir hattınki sonraki açılışta silinir | viewer ve üstü (hat sayfasının Günlük sekmesi, 3.8.0'dan beri) |
| `traces/<id>-<ad>` | bir eşlemenin trace'i açıkken (varsayılan kapalı) ya da bir operator'ın Geçmiş → Dosyaya kayıt sekmesinde başlattığı süreli kayıt sırasında (`traces/<id>-capture.log`): trafiğin kendisi, cihazın ve istemcilerinin gönderdiği her şey — bir cihazın komut isteminde yazılanlar da | varsayılan 10 MB × 3 eski dosya (`trace_max_mb`, `trace_keep`); Ayarlar → *Saklama süresi*'nde bir süre belirlenince (varsayılan kapalı) son yazılmalarından o kadar gün sonra silinir; eşlemeyle birlikte ya da bir operator tarafından Geçmiş → Dosyaya kayıt sekmesinde silinir; bir içe aktarma ya da geri yüklemenin kaldırdığı eşlemeninkiler sonraki açılışa kadar kalır | operator ve üstü (listeleme, indirme ve silme, denetim kaydına yazılır) |
| `history/<hat>/` | her eşlemenin ve CAN hattının trafik geçmişi (3.6.0'dan beri varsayılan açık): her oturumun istemci adresi ve portu, hesap ya da token adı, rolü, TLS istemci sertifikasının konusu, ne zaman başlayıp bittiği; hattın olayları ve onlara kimin yol açtığı; ve trafiğin kendisi olduğu gibi — cihazın gönderdikleri ve istemcilerinin ona gönderdikleri, bir cihazın komut isteminde yazılan parolalar da (hiçbir şey maskelenmez), CAN çerçeveleri | hat başına boyutuna kadar (varsayılan 100 MB; Ayarlar → *Trafik geçmişi*): önce en eski kayıtlar gider; silinmiş bir eşleme ya da hattınki bir admin silene kadar | viewer ve üstü: oturumlar (adresler ve kullanıcı adlarıyla) ve hat olayları; operator ve üstü: trafik (görme, arama ve indirme; her indirme denetim kaydına yazılır); admin'ler siler |
| `jobs/` | konsolun biten işleri (komutlar, diziler, dosya aktarımları, bir kartın önyükleyici işleri; 3.6.0'dan beri): her birini kimin başlattığı (hesap ya da token adı, rol, IP adresi), ne zaman, hangi eşlemede, hangi parametre değerleriyle, sonucu ve cihaza gönderilenlerle cihazın yanıtlarının dökümü, bir komutun ya da dizinin gönderdiği parolalar da (maskelenmez; bir önyükleyici işi kartın durdurma metnini ve Linux parolasını `******` olarak gösterir) | son 500 iş ya da 200 MB, ne kadar eski olurlarsa olsunlar önce en eskiler gider: *Saklama süresi* bunlara uygulanmaz, hesabı ya da eşlemeyi silmek onları bırakır | operator ve üstü: konsolun *İşler* listesi (her iş, dökümüyle) ve REST API |
| `bootenv/<eşleme kimliği>/` | bir eşlemenin kartından okunan önyükleyici ortamları: her birini kimin okuttuğu (hesap ya da token adı) ve ne zaman, kartın seri numarası ve MAC adresi, değişkenleri olduğu gibi | eşleme başına son 100, *Saklama süresi* uygulanmaz; bir eşlemeninkiler, eşleme silindikten sonraki ilk açılışta gider | operator ve üstü: konsolun önyükleyici bölmesi → *Anlık görüntüler*; admin'ler orada siler |
| yalnızca bellekte | giriş denemesi sayaçları (IP adresi, ad), sonlandırılmış oturumlar, her REST API token'ının son kullanımı, hesap başına kabul edilen son iki adımlı giriş kodu ve yanlış kodlar; asistan token'larının (yapay zekâ asistanları, test düzenekleri) yapmak için izin istedikleri, hatları hangi nedenle ayırdıkları ve baytlarıyla son 200 işlemi ile reddedilen son 100 işlemi; token'ın adı, hesabı ve kimin yanıtladığıyla | zaman penceresi bitene ya da ser2netweb durana kadar | operator ve üstü: *Asistanlar* sayfası ve REST API (asistan token'larının bölümü) |

Başarısız girişler, token'ı yüzünden reddedilen REST API istekleri, konsol / hex görünümü
açılışları ve cihaza yazan konsol oturumları bir sınıra kadar tek tek yazılır (10
dakikada 20 başarısız giriş), sonrası tek bir kayıtta toplanır. 2.8.0'a kadar başarısız bir
giriş, kullanıcı adını yazıldığı gibi kaydediyordu (yanlış alana yazılmış bir parola
olabilir); 2.8.1 bunun yerine `(unknown user)` yazar, ama eski kayıtlar yeniden yazılmaz —
aşağıda *Silme*'ye bakın.

**Veri dizini dışındaki kopyalar.** `all.log`'un her satırı stdout'a da yazılır: systemd
altında journal tutar (`journalctl -u ser2netweb`; root ile `systemd-journal` ve `adm` grupları
okuyabilir, journal'ın kendi saklama süresiyle), Docker altında container log'u (container
silinene kadar; compose'da `logging:` ile sınırlayın). Windows servisi stdout'a bir şey
yazmaz.

**Tarayıcı** cookie tutar: oturum (imzalıdır, şifreli değildir: hesap adını içerir; bir giriş
ne kadar sürüyorsa — varsayılan 8 saat, Ayarlar → *Web arayüzü erişimi*), CSRF token'ı (aynı
süre), dil (1 yıl), bir SSO girişi sırasında onun durumu (10 dakika) ve iki adımlı girişte
parola ile kod arasında hesap adı (5 dakika). `localStorage` temayı
ve panonun filtresini tutar. Başka bir sitenin cookie'si ya da betiği kullanılmaz.

**Arayüzde gösterilenler:** pano, bağlı her istemcinin IP adresini ve portunu her role,
hesabı olmayan açık erişim ziyaretçilerine de gösterir; REST API'nin durum yanıtı da
(token'la) gösterir. Bir reverse proxy arkasında, Ayarlar → *Reverse proxy* → *Güvenilen
proxy'ler*'de listelenmedikçe her yerde kaydedilen adres proxy'ninkidir.

## Host dışına neler çıkar

Yalnızca sizin kurduğunuz şeyler ve güncelleme kontrolü; web arayüzünün kendisi dışında
başka hiçbiri varsayılan olarak açık değildir.

- **Güncelleme kontrolü** (Ayarlar → *Güncellemeler*, 3.3.0'dan beri varsayılan açık):
  açılıştan 15 ila 45 dakika sonra, sonra her 24 saatte bir (*Kontrol aralığı*, üstüne
  rastgele en çok bir saat) GitHub'ın API'sine (`api.github.com`) ser2netweb'in en son sürümü
  için tek bir HTTPS isteği. İstekte `User-Agent: ser2netweb`, önceki yanıtın ETag'i
  (`If-None-Match`) ve GitHub'ın API başlıkları vardır, başka hiçbir şey yoktur: sürüm yok,
  kurulum kimliği yok, host adı yok, yapılandırmadan ya da kullanımdan hiçbir şey yok.
  Yalnızca o sürüm bu sürümden yeniyse: `github.com`'dan (GitHub'ın dosya deposundan sunulur)
  onun `update-manifest.json` ve `SHA256SUMS` dosyaları ve manifestonun onayı (attestation)
  için bir API isteği daha; bu istek her kurulum için aynıdır, yani hangi tür kurulumun
  sorduğunu söylemez. Kaynak olarak bir klasör ya da web sunucusu ayarlanınca (Ayarlar →
  *Güncellemeler* → *Kaynaklar*) onun yerine o okunur ve *Bir klasörün ya da web sunucusunun
  dosyalarını GitHub'daki sürümle karşılaştır* işareti kaldırılmadıkça GitHub'daki aynı
  sürümün manifestosuyla karşılaştırılır (`github.com`'a bir istek). GitHub (ve aradaki bir
  proxy, `HTTPS_PROXY`) her ziyarette olduğu gibi bu sunucunun IP adresini ve zamanı görür;
  GitHub'ın gizlilik bildirimi geçerlidir. Kontrol hiçbir şey indirmez ya da kurmaz. Kapatmak
  için: Ayarlar → *Güncellemeler* → *Mod*: *Kapalı: kontrol etme*, ya da `config.json`'da
  `"updates": {"mode": "off"}` (ardından `ser2netweb --reload`); kapalıyken hiçbir şey
  gönderilmez. `ser2netweb --check-update` çalıştırdığınızda bir kez kontrol eder, kapalıyken
  de. İsteğe bağlı *Yeni ser2netweb sürümü* bildirimi diğerleri gibi gider (aşağıda).
- **Bir güncellemeyi kurmak** (bir admin *Kur*'a tıkladığında,
  `POST /api/v1/updates/install` çağırdığında ya da `ser2netweb --update` çalıştırdığında;
  *Mod*: *İndir* ya da *Otomatik* seçiliyse yalnızca indirme, bir sürüm bulunur bulunmaz;
  *Otomatik* bir yama sürümünü ya da bir adminin onayladığı sürümü bakım penceresinde
  kendiliğinden kurar): sürümün bu kuruluma
  ait dosyası `github.com`'dan alınır ve GitHub'ın API'sine o dosyanın onayı (attestation)
  sorulur. İki istek de dosyayı adlandırır; yani GitHub o zaman hangi tür kurulumun sorduğunu
  da görür (Windows exe'si, CPU'suna göre Linux binary'si, Python wheel'i); yine sürüm yok,
  kimlik yok, yapılandırmadan hiçbir şey yok ve aynı `User-Agent: ser2netweb`. Kaynaklar bir
  kontroldeki gibi sorulur; Linux servisinin kurulum programı da kendi doğruladıkları için
  GitHub'a bir kez daha sorar. Kaynak bir klasörse hiçbir şey gönderilmez; kaynak bir web
  sunucusuysa dosya isteğini o görür. Bir pip kurulumunu pip günceller; onun istekleri
  pip'in kendi istekleridir: ayarlı olduğu paket dizinine (varsayılan PyPI), Python sürümünü
  ve sistemi adlandıran pip User-Agent'ıyla. Bir kurulumu kimin istediği ve doğrulanamayan
  bir sürümü kimin onayladığı denetim kaydındadır; onay, güncelleme bitene kadar veri
  klasöründeki `updates/staged/` içinde de durur.
- **LAN cluster üzerinden güncellemeler** (yalnızca LAN cluster açıkken): *Mod*'u *İndir*
  ya da *Otomatik* olan bir düğüm, doğruladığı sürümü diğer düğümlere aktarır. Diğer düğümlerin kurulumlarının
  aldığı dosyaları kendisi için olduğu gibi indirir ve GitHub'a onların onaylarını sorar;
  yani GitHub o zaman bu adresin arkasında hangi tür kurulumlar olduğunu da görür. Bunları
  veri klasöründe `updates/relay/` içinde saklar (yalnızca en yeni sürümü). Kaynağı başka bir
  düğüm olan bir düğüm (`peer <düğüm>`) GitHub yerine o düğüme sorar; yalnızca yerel ağda ve
  cluster anahtarıyla imzalı olarak: sürümün manifestosunu, `SHA256SUMS`'unu ve kendi
  kurulumunun dosyasını. Aktaran düğüm hangi dosyayı hangi adrese gönderdiğini kaydeder. Her
  düğümün diğer düğümlere (anahtarla) verdiği yanıt artık kurulumunun bir sürümün hangi
  dosyasını aldığını ve kurulum programının türünü de söyler. Aktaran düğümün GitHub'a
  istekleri dışında bunların hiçbiri yerel ağın dışına çıkmaz. Bir küme dağıtımı (bir
  admin'in *Düğümleri güncelle…*'si) sorduğu her düğüme, cluster anahtarıyla imzalı olarak,
  sürümü, dağıtımın kimliğini, admin'in hesabını ve düğümün adını gönderir; o düğümün
  denetim kaydı bunları tutar. Dağıtımı yöneten düğüm, düğümlerin adlarını, adreslerini,
  sürümlerini ve durumlarını bir sonraki dağıtıma kadar `updates/rollout.json` içinde tutar.
  Her düğümün diğer düğümlere yanıtı, kurulum programının onu yeniden başlatıp
  başlatmadığını, son kurulumunun nasıl bittiğini ve böyle bir isteği kabul edip etmediğini
  de söyler. 3.5.0'dan beri güncelleme halkasını da (erken ya da ana) ve kurulumu kendisinde
  başarısız olan sürümleri (nedenini değil) söyler; ana halkadaki bir düğüm erken halka
  düğümlerinin adlarını, sürümlerini, son kurulumlarını, başarısız sürümlerini ve onlardan en
  son ne zaman ses geldiğini `update-state.json` içinde tutar (bir sürüm önerilirken bir
  hafta boyunca ses gelmeyen düğüm silinir).

- **Bildirimler** (Ayarlar → *Bildirimler*, varsayılan kapalı): webhook'a (Slack, Microsoft
  Teams, Discord, Telegram, herhangi bir JSON servisi) ve/veya e-postayla. Her mesaj host'u,
  kurulumu ve eşlemeyi adlandırır. *İstemci bağlandı / bağlantısı kesildi* istemcinin IP
  adresini ve portunu; *Bu arayüzde başarısız giriş denemesi* hesap adını (ya da
  `(unknown user)`) ve IP adresini; *Seri cihaz kayboldu* ve *Eşleme başlatılamadı* hatayı;
  *Trafik içeriği eşleşti* (bir eşlemenin içerik kuralları, varsayılan olarak hiç yok)
  trafikten eşleşmenin çevresindeki bir alıntıyı olduğu gibi ekler. *Kişisel verileri gönderme* adresleri yalnızca ağlarıyla (`10.0.5.x`, IPv6 /48)
  gönderir, hesap adlarını ve trafik alıntılarını hiç göndermez; *Her alıcıya ayrı bir mesaj gönder* e-posta
  alıcılarının birbirini görmesini önler. *Parolasız Microsoft 365* seçiliyse uygulamanın tenant
  ID'si, client ID'si ve client secret'ı erişim anahtarı (token) için `login.microsoftonline.com`'a,
  mesaj da `smtp.office365.com`'a gider. Verinin nereye (ve yurt dışına) gideceği
  seçtiğiniz servise bağlıdır.
- **Syslog (RFC 5424)** (Ayarlar → *Syslog (RFC 5424)*, varsayılan kapalı): seçilen akışları
  (*audit* denetim kayıtları, *alerts* uyarılar ve/veya *system* `all.log` satırları) UDP, TCP
  ya da TLS üzerinden ayarladığınız toplayıcıya aktarır. Her ileti host/kurulum adını ve akışa
  ait yapılandırılmış alanları taşır. *Syslog iletilerinde kişisel verileri gönderme*, IP
  adreslerini yalnızca ağlarıyla (`10.0.5.x`, IPv6 /48) gönderir, hesap adlarını ve trafik
  alıntılarını çıkarır. UDP ya da düz TCP üzerinden kayıtlar ağda şifresiz gider; güvenilmeyen
  ağlarda TLS (sertifika doğrulaması varsayılan açık) kullanın.
- **LDAP girişi:** kullanıcı adı ve parola ayarladığınız dizin sunucusuna gider; rolü seçmek
  için grupları okunur. Yalnızca ad ve rol saklanır.
- **SSO (OIDC) girişi:** tarayıcı kimlik sağlayıcıya gider; ser2netweb yalnızca kullanıcı adını
  (ayarladığınız claim), rolü ve sağlayıcının kişiye verdiği kimliği (`sub`) saklar.
- **MQTT / Sparkplug** (eşleme başına, varsayılan kapalı): cihazın verisi broker'a gider.
- **LAN cluster** (varsayılan kapalı): yerel ağda imzalı UDP beacon'ları (kurulum kimliği,
  adı — ayarlanmamışsa host adı —, web arayüzü adresi, host'un en çok 32 IPv4 adresi, bir
  açılış kimliği ve zaman); anahtarı olan düğümler birbirinin eşlemelerini ve istemci
  sayılarını görür, istemci adreslerini görmez; bir eşin değiştirdiği düğümün denetim kaydı
  o eşi ve kullanıcısını adlandırır (`cluster-peer:DÜĞÜM/KULLANICI`).
- **Filo güncellemeleri** (yalnızca bir admin'in orada eklediği uzak düğümler için ve
  yalnızca bir admin sayfayı açıkken ya da orada bir işlem yaparken): o düğümlerin REST
  API'sine, girilen adrese, her biri için saklanan token'la (`Authorization: Bearer`)
  istekler — HTTPS üzerinden onaylanan sertifikaya, düz HTTP üzerinden yalnızca *Bu ağa
  güveniyorum* ile işaretlenen bir düğüme (token yolda okunabilir). Düğümün ne çalıştırdığını
  ve güncelleme kontrolünün ne bulduğunu sorar, admin'in tıkladığını yapar (kontrol, onay,
  kurulum); düğümün denetim kaydı bunları token'ın adıyla yazar. *Düğümde oluştur*, bir
  admin'in yazdığı kullanıcı adını, parolayı ve iki adımlı giriş kodunu bir token
  oluşturulsun diye o düğüme bir kez gönderir; burada saklanmaz, log'a yazılmaz. Token'lar
  düğüm kaldırılana kadar `config.json`'da (açık metin olarak: gönderilirler) ve
  `backups/`'ta tutulur.
- **Ağ taraması** (Filo güncellemeleri → *Ağı tara…*, yalnızca bir admin başlatınca): girilen
  aralığın her adresine (en çok 256, özel, link-local ya da loopback bir ağdan) en çok dört
  portta, HTTPS ve HTTP üzerinden birer `GET /api/v1/health` isteği — token yok, parola yok,
  `User-Agent: ser2netweb`. Orada yanıt veren her şey bu düğümün adresini görür; ser2netweb
  olarak yanıt verenlerin listesi bir sonraki taramaya kadar bellekte kalır; denetim kaydı
  kimin hangi aralığı taradığını yazar (`fleet_scan`).
- **Trafik geçmişi** (3.6.0'dan beri varsayılan açık): hiçbir parçası host'tan kendiliğinden
  çıkmaz. Biri onu indirdiğinde (Geçmiş sekmesi, `GET /api/v1/history/.../export`; her indirme
  kim, hangi hat, hangi aralık ve biçimle denetim kaydındadır) ya da REST API üzerinden
  okuduğunda çıkar; *Geçmiş: okuma* kapsamlı bir token'la da (bir toplayıcı). *history_paused*,
  *history_gap* ve *history_broken* bildirimleri hattı ve nedeni bildirir, trafiği değil. Bir
  indirme hattın tuttuğunu içerir: istemci adresleri, kullanıcı adları ve trafiğin kendisi,
  bir cihaza yazılan parolalar dahil. LAN cluster'ın başka bir düğümü ve bu düğümü, burada
  *Geçmiş: okuma* kapsamı olan bir token'la *Filo güncellemeleri*'ne eklemiş bir düğüm (yalnızca
  bu: kapsamı olmayan bir token, rolü ne olursa olsun, ondan hiçbir şey okuyamaz) de onu kendi
  oturum açmış kullanıcıları için okur (3.6.0: oradaki Tüm geçmiş sayfası, bir hattın Geçmiş
  sekmesi): cluster isteği o düğümün kullanıcısını ve rolünü bildirir, bu düğüm onlara kendi
  kurallarını uygular ve bir indirmeyi `cluster-peer:<düğüm>/<kullanıcı>` olarak kaydeder;
  filo isteği o düğümün kullanıcısını bildirir (`X-Ser2net-Acting-User`), bir indirmeyle onun
  beyanı olarak kaydedilir; bir cluster düğümünün oturum araması oturumların adreslerini ve
  kullanıcı adlarını görür. Düz HTTP sunan cluster düğümleri arasında ağda açık metin olarak
  gider.
- **Trafik geçmişinin arşiv hedefleri** (Ayarlar → *Trafik geçmişi* → *Arşiv hedefleri*,
  varsayılan olarak hiçbiri; yalnızca adminler): bir adminin eklediği her hedef, hatlarının
  geçmişini dosya dosya alır ve dosyaları tuttuğu sürece tutar (ser2netweb orada hiçbir şeyi
  silmez): bir indirmenin içereceği şeyi — istemci adresleri, kullanıcı adları, trafiğin
  kendisi, bir cihaza yazılan parolalar dahil — seçilen biçimde, hattı, düğümü ve hattın zincir
  başını belirten bir `.sha256` dosyasıyla. Bu bilgisayardaki bir klasöre (bağlanmış bir ağ
  paylaşımı onu öteye gönderir), bir SFTP sunucusuna (ana makine anahtarını bir admin
  onaylar), bir FTPS ya da HTTPS (WebDAV, S3 uyumlu) sunucusuna (sertifika denetlenir), bir SMB
  paylaşımına (şifreli) ya da — yalnızca *Bu ağa güveniyorum* ile — düz FTP'ye, şifrelemesiz
  SMB'ye ya da `http://` adresine gider; bu sonuncularda yoldaki herkes onu okuyabilir.
  *Yapılandırma yedekleri de* ile bir hedef, her değiştiğinde `config.json`'u da alır:
  hesapların parola özetleri, API token'larının özetleri, içindeki diğer sırlar (hedeflerin
  kimlik bilgileri de; indirilen bir yedekte olduğu gibi oturum anahtarı olmadan) —
  **yalnızca şifrelenmiş olarak**, adminin yedek parolasının verdiği anahtar çiftine (X25519,
  AES-256-GCM; düğümde yalnızca açık anahtarı saklanır, bu yüzden oradaki hiçbir şey — ne veri
  klasörünün bir kopyası ne de indirilen bir yedek — bir yedeğin şifresini çözemez, yalnızca
  parola çözebilir; her yedek ayrıca parolanın verdiği ikinci bir anahtarla mühürlenir, böylece
  bir hedef yedek üretemez). Verinin bundan sonra
  nerede (ve yurt dışında olup olmadığı) seçtiğiniz hedefe bağlıdır. Bir hedefin her
  değişikliği denetim kaydındadır; *archive_failing* ve *archive_behind* bildirimleri hedefi ve
  hattı bildirir, trafiği değil.
- **Yapay zekâ asistanları** (Ayarlar → *Yapay zekâ asistanları (MCP)*, varsayılan olarak kapalı,
  3.13.0'dan beri): ser2netweb kendiliğinden hiçbir şey göndermez; ama REST API token'ı olan bir
  asistan hatların adlarını ve durumlarını, operator token'ıyla ya da *Geçmiş: okuma* kapsamıyla
  kayıtlı trafiği de okur ve modelini çalıştıran şirkete, belki yurt dışına, iletir. Oturumların
  kullanıcıları ve istemci adresleri yanıtlarında yer almaz; trafikte kişisel veri ve parolalar
  olabilir. Asistan token'ıyla (3.14.0) yalnızca token'daki hatları okur ve onlarda işlem yapabilir;
  böyle bir hatta bir insan çalışırken asistana o kişinin hesap adı söylenir. `all.log` her çağrının
  token'ını, aracını ve hattını; denetim kaydı bir asistan token'ının ne yaptığını (kaç bayt
  gönderdiğini, ilk CAN çerçevelerini, Modbus değerlerini ve kayıtlı bir diziye verilen değerleri
  olduğu gibi), kimin onayladığını ya da devraldığını yazar
  ([Yapay zekâ asistanları](kilavuz/ai-assistants.md), [laboratuvarda](kilavuz/ai-lab.md)).
- **Telemetri yok.** ser2netweb yukarıdakiler dışında kendiliğinden bağlantı kurmaz: kullanım
  istatistiği yok, çökme raporu yok; güncelleme kontrolü de bu kurulum hakkında hiçbir şey
  söylemez. Web arayüzü yalnızca kendi dosyalarını yükler (font, CDN ya da analitik yok;
  Content-Security-Policy başka bir şeye izin vermez).

## Daha az tutan ayarlar

| Ayar | Etkisi | Varsayılan |
|---|---|---|
| Ayarlar → *Denetim kaydı* → *all.log'daki web arayüzü istekleri* | yalnızca değişiklikler ve reddedilen istekler, ya da hiçbiri | her sayfa ve değişiklik |
| `SER2NETWEB_LOG_STDOUT=off` (systemd: `ser2netweb.service` ve `ser2netweb@.service`'te yorum satırı olarak; `ser2netweb-standalone.service`'e `systemctl edit` ile ekleyin) | log satırları yalnızca `all.log`'da, journal / Docker kopyası yok | açık |
| Ayarlar → *Bildirimler* → *Kişisel verileri gönderme* | adresler ağlarıyla, hesap adları ve trafik alıntıları yok | kapalı |
| Ayarlar → *Bildirimler* → *Her alıcıya ayrı bir mesaj gönder* | her alıcıya ayrı e-posta | kapalı |
| Ayarlar → *Syslog (RFC 5424)* → *Syslog iletilerinde kişisel verileri gönderme* | IP adresleri ağlarıyla, hesap adları ve trafik alıntıları yok | kapalı |
| Ayarlar → *Saklama süresi* | o kadar günden eski log kaydı, yedek ya da trace kalmaz | kapalı |
| Ayarlar → *Trafik geçmişi* → bir hattın boyutu ya da *kapalı* (Geçmiş sekmesinde de; admin'ler) | o hattın oturumlarının ve trafiğinin daha küçük bir geçmişi ya da hiç geçmişi (kaydettikleri orada silinene kadar kalır). Bu ayarlar `config.json`'ın `history` bölümündedir; 3.5 ve öncesi onu ilk kayıtta siler: 3.5 ya da öncesi bir değişiklik kaydettikten sonra düğüm yeniden yükseltildiğinde her hat, bir admin'in kapattığı bir hat da, yeniden kapatılana kadar varsayılan boyutla yeniden kaydeder | hat başına 100 MB, açık |
| Ayarlar → *Kullanıcılar* → *Giriş yapılmayan LDAP / OIDC hesaplarını kaldırma süresi* | kullanılmayan dizin hesapları kaldırılır (bir admin, yerel bir hesap ya da son hesaplar hiçbir zaman) | kapalı |
| Ayarlar → *Web arayüzü erişimi* → *Giriş bilgilendirmesi* | giriş sayfasında bir bildirim (ör. aydınlatma metni) ve bağlantısı | yok |
| Ayarlar → *Güncellemeler* → *Mod*: *Kapalı: kontrol etme* | güncelleme kontrolü yok: GitHub'a hiçbir şey gönderilmez | açık (*Bildir*: günde bir kez) |
| Ayarlar → *Güncellemeler* → *Bir klasörün ya da web sunucusunun dosyalarını GitHub'daki sürümle karşılaştır* işaretsiz | kaynak bir klasör ya da web sunucusuyken GitHub'a hiçbir şey gönderilmez | işaretli |

## Erişim talepleri

Birine hakkında neyin kaydedildiğini göstermek için: Ayarlar → *Denetim kaydı*, hesabına göre
filtreleyin (ve IP adresini arayın), sonra *CSV*. Makinede `all.log*` ve `logs/*.log`
dosyalarında adı ve adresi, journal'da (`journalctl -u ser2netweb | grep …`) ya da
`docker logs`'ta arayın. Gerisi hat ve kart başınadır:
- trafik geçmişi: *Tüm geçmiş* → *Oturumlarda ara* bir kişinin oturumlarını hesabına ya da
  adresine göre bulur; bir oturumun trafiği hattının Geçmiş sekmesindedir, orada görülür ve
  indirilir;
- konsol işleri: `GET /api/v1/console/jobs` (operator token'ı) her işin hesabını ve adresini
  verir (`by`, `ip`), makinedeki `jobs/*.json` dosyaları da; bir işin *Döküm*'ü konsolun
  *İşler* listesindedir;
- önyükleyici ortamları: `bootenv/` içindeki dosyalar onları kimin okuttuğunu yazar (`by`).

## Silme

**Bir kişi:**
1. Ayarlar → *Kullanıcılar* → *Sil*. Bir LDAP / SSO hesabı, dizin ona hâlâ bir rol veriyorsa
   bir sonraki girişte geri gelir: onu orada da kaldırın.
2. Ayarlar → *Yapılandırma yedekleri* → *Yedeklerden çıkar* (silmeden önce alınan yedekler
   hesabı, parola hash'ini ve kendisi için kaydettiği konsol komutlarını hâlâ içerir: hepsi
   çıkarılır). Bu, hesabın kayıtlarını her yedeği kimin yazdığını
   tutan `backups/authors.json`'dan da çıkarır: kendisi olarak, erişim token'larıyla ya da
   başka bir küme düğümü üzerinden (`cluster-peer:DÜĞÜM/AD`), harf büyüklüğüne bakmadan; adını
   da diğer kayıtların tuttuğu isteklerden çıkarır. O sürümler bundan sonra zamanlarına yakın
   denetim kayıtlarını gösterir (3. adım). Hesabın bir sürümü koruduğu yerde adını
   `backups/kept.json`'dan da çıkarır (sürüm korunmaya devam eder; not yazıldığı gibi kalır:
   onu kaldırmak için notu düzenleyin ya da sürümün korumasını kaldırın); yalnızca
   `kept.json`'da kalmış bir ad da orada sunulur. Hiçbir yedekte hesap olmamış bir ad (başka
   bir küme düğümündeki bir kullanıcı gibi) orada sunulmaz: *Tüm yedekleri sil* authors.json'u
   da onlarla birlikte siler (*Değişiklik geçmişi*'nde korunan sürümler hariç: önce
   korumalarını kaldırın). Hesabın kendi kayıtlı konsol komutları, silmeden önceki yedeklerde
   onun adıyla, o yedekler silinene kadar kalır.
3. Log'lar: ser2netweb log'larını düzenlemez; kayıtlar döndükçe gider (yukarıda). Daha erken
   kaldırmak için ser2netweb'i durdurun ve `audit.log*` ile `all.log*` dosyalarını silin ya da
   düzenleyin (bu, içlerindeki herkesin kayıtlarını da kaldırır: kendi kurallarınıza göre
   karar verin); journal için `journalctl --rotate` ardından `journalctl --vacuum-time=…`,
   Docker'da container'ı yeniden oluşturun.
4. Trafik geçmişi: o da kayıt kayıt düzenlenmez; kayıtları her hattın boyutu dolduğunda gider.
   Daha erken kaldırmak için bir admin, kişinin kullandığı hatların geçmişini siler (Ayarlar →
   *Trafik geçmişi* ya da hattın Geçmiş sekmesi → *Bu geçmişi sil*: kayıt yapan bir hat boş bir
   geçmişle sürer; denetim kaydına yazılır); bu, o hatlardaki herkesin kayıtlarını da kaldırır.
5. Konsol işleri ve önyükleyici ortamları: yalnızca sayıya ve boyuta göre giderler (yukarıda).
   Daha erken kaldırmak için ser2netweb'i durdurun ve kişinin `jobs/` içindeki dosyalarını
   silin: her iş, hesabı yazan (`by`; onu durduran: `stopped_by`) bir `<bitiş>-<kimlik>.json` ile yanındaki
   `<bitiş>-<kimlik>.transcript.gz`'dir. Kişinin okuttuğu önyükleyici ortamlarını bir admin
   konsolun önyükleyici bölmesinde → *Anlık görüntüler*'de siler; ser2netweb dururken
   `bootenv/` içindeki dosyaları da silinebilir.
6. Önceden gönderilmiş bildirimler gittikleri sohbette ya da posta kutusunda kalır.

Aynı adımlar, 2.8.0'a kadarki sürümlerin başarısız girişler için kaydettiği yazılmış
kullanıcı adlarını da kaldırır (`audit.log*`'da `login_failed`, `all.log*`'da
`failed login for …`, journal ve bildirimler).

**Tüm kurulum:** ser2netweb'i durdurun ve veri dizinini silin (sertifikayı yeniden kullanmak için
`tls/`'i bırakın); Docker: `docker compose down -v`. Dizinin dışındaki kopyalar (yukarıda:
journal, container log'u, Windows olay günlüğü) kendi kurallarıyla gider. Yalnızca
`config.json`'u silmek yetmez:
denetim kaydı ve yedekler kalır ve sonraki admin onları görür. Rehberin
[*Yapılandırma & durum dosyaları*](kilavuz/configuration.md) bölümüne bakın.

## Kayıtlarınız için (VERBIS, işleme kaydı)

Doldurmanız için bir başlangıç; hukuki tavsiye değildir, eksiksiz bir kayıt da değildir.

| Kategori | Veri | Amaç (doldurun) | Alıcılar | Saklama |
|---|---|---|---|---|
| Kimlik | hesap adları (e-posta adresi olabilir) | seri ağ geçidine erişimin yönetimi | kullanılıyorsa dizininiz / kimlik sağlayıcınız | silinene kadar + `backups/` |
| İşlem güvenliği | IP adresleri, girişler ve başarısız girişler, web arayüzü istekleri, değişiklikler | bilgi güvenliği, denetim izi | kullanılıyorsa bildirim servisi | log dönüşü (yukarıda) |
| İletişim | bildirim e-posta alıcıları | uyarıların gönderilmesi | posta sunucunuz / sohbet servisiniz | değiştirilene kadar |
| Bağlanan cihazların verisi | trafik geçmişi, trace dosyaları, konsol işlerinin dökümleri, önyükleyici ortamları, MQTT verisi | (cihazlara bağlı) | kullanılıyorsa MQTT broker ve arşiv hedefleri | her birinin sınırları (yukarıda) |

Veri sorumlusunu, ilgili kişi gruplarını (personel, yükleniciler, …), hukuki sebebi, yurt
dışına aktarımları (hangi servisler, nerede) ve kendi saklama kurallarınızı doldurun.
