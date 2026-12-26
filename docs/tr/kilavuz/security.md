---
title: "Güvenlik: parolalar, TLS, roller, ağ"
description: "Web arayüzü varsayılan olarak 127.0.0.1'de ve parolalıdır: TLS, izinli istemciler, roller, iki adımlı giriş, oturumlar, gizli bilgiler; ağa açmadan önce."
---

**🌐 [Türkçe](security.md) · [English](../../user-guide/security.md)**

# Güvenlik

Arayüz **varsayılan olarak parola korumalı**. Varsayılan bind **127.0.0.1**; ağa açmak
için açılışta IP seçimi gerekir ve TLS'siz ağ bind'inde uyarı verilir. LAN'a açılan
kurulumlarda TLS (`admin_ui.tls_*`) ve eşleme bazlı `allowed_client_ips` önerilir.
Raw TCP düz-metindir — güvensiz ağlarda dikkat. Allowed/priority listesinde tek başına
`0.0.0.0`/`::` "herkes" demektir, IPv4 ve IPv6 istemciler birlikte; `0.0.0.0/0` tüm IPv4,
`::/0` tüm IPv6 istemciler demektir. IPv4-mapped bir girdi (`::ffff:192.168.1.0/120`)
eşlediği IPv4 adreslerine uyar. IP adresi ya da ağ olmayan bir girdi (bir host adı, bir
aralık, virgülle birleştirilmiş bir liste — yalnızca elle düzenlenmiş bir `config.json`'da
olabilir, her düzenleme onu reddeder) dışarıda bırakılır; açılış log'u, eşlemenin başlangıcı
ve düzenleme formu bunu söyler. Hiçbir girdisi kullanılamayan bir izin listesi her istemciyi
reddeder (2.9.0'dan önce herkesi kabul ediyordu). Bir eşlemenin seri portu yalnızca cihaz
yolu ya da COM
adı olabilir; pyserial URL işleyicileri (`socket://`, `rfc2217://`, `spy://`, `loop://`, ...)
port olarak kabul edilmez.

**Eşleme başına TLS:** TLS'li bir dinleyici (TCP sunucu, Modbus gateway) kendi sertifikasını
ve anahtarını sunar; **İstemci CA sertifika dosyası** (`network.tls_client_ca`) verilirse
yalnızca sertifikası bu dosyadaki bir sertifikaya zincirlenen istemcileri alır (stunnel
`verify` ya da Modbus/TCP Security istemcilerinin beklediği karşılıklı TLS) ve her istemcinin
sertifika konusunu loglar; izin listesi yine önce denetlenir. Dışarı bağlanan bir eşleme her
bağlantıda sunucu sertifikasının SHA-256 parmak izini loglar ve onu bir **CA sertifika
dosyasıyla** (`network.tls_ca`: sertifika ona zincirlenmeli ve uzak sunucunun adını
taşımalı) ve/veya bir **sunucu sertifikası parmak iziyle** (`network.tls_fingerprint`;
sertifika değişmeden önce yenisini de listeye ekleyin) denetler; sertifikası ve anahtarı
isteğe bağlıdır ve istemci sertifikası isteyen bir sunucuya sunulur. **CA dosyası ya da
parmak izi olmadan dışarı bağlanan TLS yalnızca şifreler:** ağ yolundaki herkes kendini
sunucu gibi gösterebilir. CA dosyası PEM (bir ya da daha çok sertifika) ya da DER olabilir
ve içindeki her sertifikaya güvenilir, kendinden imzalı bir sunucunun kendi sertifikası da.
Şifreli bir anahtar parolasını ister (**TLS anahtar parolası**, `network.tls_key_password`;
yönetim arayüzü için Ayarlar → *Yönetim arayüzü için TLS (HTTPS)* altında *Anahtar
parolası*, `admin_ui.tls_key_password`): ser2netweb
konsolda asla parola sormaz; parola yoksa eşleme, yönetim arayüzünün anahtarındaysa açılış,
bunu söyleyen bir hatayla durur. Form ve REST API bir eşlemenin dosyalarını kaydederken
yükler ve yönetim arayüzünün kendi anahtarını reddeder; form kayıtlı anahtar parolasını hiç
göstermez, REST API de viewer token'ına maskeli verir.
**Dosyaları tarayıcıdan yükleme** (admin): dosyaları sunucuya kopyalamak yerine, Ayarlar →
*Yönetim arayüzü için TLS (HTTPS)* altındaki *Bu bilgisayardan sertifika ve anahtar yükle…*
yönetim arayüzünün sertifika ve anahtarını alır, ayarlar ve yeni bağlantılara hemen sunar;
bir eşlemenin formundaki (**TLS** bölümü) *Bu bilgisayardan TLS dosyaları yükle…* ise bir sertifikayı
anahtarıyla ve/veya yanında durduğu alanın CA dosyasını alır ve yollarını formun alanlarına
yazar (form uygulanınca geçerli olurlar). Her biri en fazla 256 KB olan PEM dosyaları (CA
dosyası DER de olabilir). Saklanmadan önce ser2netweb'in yükleyeceği gibi yüklenirler:
sertifikaya ait olmayan bir anahtar, parolası verilmemiş şifreli bir anahtar ya da
sertifika içermeyen bir CA dosyası reddedilir; yönetim arayüzünün anahtarı bir eşleme için
(ya da bir eşlemeninki yönetim arayüzü için) de reddedilir, başka biçimde yazılmış bir
kopyası ya da başka bir sertifikayla da (açık anahtarlar karşılaştırılır). Dosyalar veri
klasörünün `tls/` dizininde `uploaded-<hash>-cert.pem` / `-key.pem` / `-ca.pem` adlarıyla,
her biri kendi özetiyle adlandırılarak (bir yükleme kullanılan bir anahtarın yerine geçmez),
yalnızca ser2netweb'in çalıştığı hesabın okuyabileceği şekilde saklanır ve her yükleme
denetim kaydına yazılır (`admin_tls_upload`, `tls_upload`). Daha önce yüklenen dosyalar siz
silene kadar orada kalır (bir yapılandırma yedeği onları hâlâ gösteriyor olabilir); sunucuda
zaten bulunan dosyalar için yol alanları eskisi gibi çalışır. Sertifika yönetilemeyen yerlerde güvenilmeyen
ağın önünde bir VPN (WireGuard) ya da stunnel seçenektir.

**HSTS:** admin TLS açıkken sayfalar ve REST API yanıtları bir yıllık `max-age` ile
`Strict-Transport-Security` taşır. Sertifikaya güvenen ve arayüze host adıyla (IP adresiyle
değil, sertifika uyarısı geçilerek de değil) gelen bir tarayıcı, her ziyaretten sonra bu süre
boyunca o ad için her portta yalnızca https:// kullanır: aynı addaki düz HTTP ya da
self-signed başka web arayüzleri o tarayıcıda açılmaz, TLS kapatılınca bu arayüz de.
**Ayarlar → Yönetim arayüzü için TLS (HTTPS) → HSTS max-age (saniye)** (`admin_ui.hsts_max_age`, 0 ile 63072000 saniye
arası) bunu hemen değiştirir; 0, tarayıcıların bunu unutmasını sağlayan `max-age=0`
gönderir. TLS'yi kapatmadan önce 0 yapın ve kullanıcıların arayüzü bir kez açmasını bekleyin.

**Yönetim arayüzünün sertifikası:** Ayarlar → *Yönetim arayüzü için TLS (HTTPS)* ayarlı
sertifikanın adını, diğer adlarını ve geçerlilik aralığını (UTC) gösterir; süresi dolmuşsa,
henüz geçerli değilse ya da 30 gün içinde bitecekse işaretler. Açılış log'u da aynı satırı
yazar (bu durumlarda WARNING olarak); self-signed ve bir CA'nın verdiği sertifika için aynı
şekilde. *Self-signed sertifika üret* toplam 825 gün geçerli, şu andan bir gün öncesinden
başlayan bir sertifika üretir; böylece saati biraz geride olan istemciler onu hemen kabul
eder (`cryptography` paketi olmayan bir kaynak kurulumu `openssl` komutunu kullanır, onun
sertifikası şu andan başlar). Tarihleri sunucunun saatinden alınır: saat yanlışken üretilen
bir sertifika, saati doğru olan istemcilere süresi dolmuş ya da henüz geçerli değil görünür;
bu yüzden saat olabileceğinden erkeni gösteriyorsa sayfa uyarır (bkz. [*Saat
senkronizasyonu*](service.md#saat-senkronizasyonu)).

**Bağlantı sınırları:** TLS'li bir eşlemede `allowed_client_ips` listesinde olmayan bir host,
TLS el sıkışmasından önce kapatılır; el sıkışma 15 sn içinde bitmelidir ve bir adresten aynı
anda en fazla 32 (toplamda 128) el sıkışma yürür. Fazlası, bunlardan birinin bitmesini 15 sn'ye
kadar bekler (bir adresten en fazla 64, toplamda 256 bağlantı); böylece bir istemcinin toplu
yeniden bağlanması reddedilmez, sırayla karşılanır. Kapasite, `kick_old_user` ve "Busy"
satırı yine el sıkışmadan sonra gelir. Yönetim arayüzü, bağlandıktan ya da son yanıttan sonra
`admin_ui.request_timeout_s` (10 sn) içinde tam bir istek başlığı göndermeyen, ardından
istek gövdesi gelmeyi kesen (gövdeye bu süre artı gelen her KiB için bir saniye tanınır) ya
da bir yanıttan bu süre boyunca hiçbir şey almayan bağlantıyı kapatır (konsol WebSocket'i
süreye tabi değildir) ve aynı anda en fazla `admin_ui.max_connections`
(256), bir adresten en fazla `admin_ui.max_connections_per_ip` (64) bağlantı kabul eder;
TLS el sıkışması bir eşleminkiyle aynı sınırlara tabidir. Bu adres başına sınırlarda bir
IPv6 istemci /64 ağıyla sayılır (bir makine /64'ünün her adresini kullanabilir). Bu
anahtarlar yalnızca `config.json`'dadır (0 = sınır yok); bir reverse proxy arkasında tüm
kullanıcılar proxy'nin adresinden gelir, gerekirse adres başına sınırı yükseltin. Süreç açık dosya sınırına
yaklaşınca yeni bağlantılar (her eşlemeye ve arayüze) log'a bir satır yazılarak reddedilir;
böylece seri portlar, log'lar ve yapılandırma ihtiyaç duydukları dosyaları açabilir.

**UDP eşlemeleri:** `allowed_client_ips` her datagram için denetlenir, ama baktığı şey
datagram'ın kaynak adresidir ve ağdaki bir gönderici bu adresi taklit edebilir; yani UDP'de
izin listesi kimlik doğrulama değildir. Yanıt adresi yoksa izinli her gönderici (ya da izinli
bir adresi taklit eden biri) tek bir datagram'la cihazın çıktısını devralır, salt okunur
eşlemede bile; göndericinin her değişimi loga yazılır (en fazla dakikada bir). Çıktıyı doğru
makinede tutmak için bir **yanıt adresi** girin. Güvenilmeyen ağlarda TLS'li bir TCP eşlemesi
ya da bir güvenlik duvarı kullanın.

**MQTT komutları (Modbus edge modu):** yazılabilir noktalar, broker'ın `<topic>/<nokta>/set`
topic'ine ya da Sparkplug B'de `spBv1.0/<group>/NCMD/<node>` ve
`spBv1.0/<group>/DCMD/<node>/<cihaz>` topic'lerine yayın yapmasına izin verdiği her
istemciden değer alır. ser2netweb bu istemcilerin kimliğini kendisi doğrulamaz ve
`allowed_client_ips` yalnızca Modbus/TCP portunu kapsar; asıl yetkilendirme broker'ın erişim
kurallarıdır (ACL): komut topic'lerine yalnızca çıkışları anahtarlaması gereken istemciler
yayın yapabilsin, broker'a TLS ve kullanıcı adı/parola ile bağlanın. **Salt okunur** her
yazmayı reddeder. MQTT'den yazma alan eşlemeler panoda **CMD**, broker bağlantısında TLS ya
da kullanıcı adı yoksa **CMD ⚠** etiketiyle gösterilir (ayrıca açılışta loga uyarı düşer).
`<topic>/tx`'i cihaza yazan bir seri eşleme için de aynısı geçerlidir (o da **CMD**).
Örneğin `plant/line3` ana topic'i için bir Mosquitto `acl_file`:
```
user ser2netweb
topic readwrite plant/line3/#
user scada
topic write plant/line3/+/set
topic read plant/line3/#
user historian
topic read plant/line3/#
```

**Açık erişim (isteğe bağlı):** yalnızca güvenilir ağlar için, bir admin
**Ayarlar → Web arayüzü erişimi**'nden *Web arayüzü için giriş (parola) zorunlu olsun* işaretini kaldırıp ziyaretçilere bir rol
(`viewer` salt-okunur / `operator` / `admin`) verebilir. Oturum açmak yine mümkündür
(kendi rolünüz geçerli olur), RBAC ve CSRF aynen uygulanır, **REST API her zaman
token ister**. Açık erişim yalnızca arayüze **IP adresi, `localhost` veya makinenin
kendi adıyla** gelindiğinde geçerlidir — başka bir alan adıyla (ör. DNS-rebinding yapan
kötü niyetli bir sayfa) gelen istekler giriş ekranına yönlendirilir. Ters proxy arkasında
proxy özgün adı `X-Forwarded-Host` ile iletmelidir (iletmiyorsa girişi açık tutun).
LAN cluster'daki **diğer düğümler** yalnızca oturum açınca görünür ve yönetilebilir;
erişim kapatılınca/rol değişince açık konsollar da kapanır. Açıkken arayüzde uyarı
gösterilir ve açılışta loga yazılır.

**Giriş bilgilendirmesi (isteğe bağlı):** **Ayarlar → Web arayüzü erişimi → Giriş
bilgilendirmesi**, giriş ve ilk kurulum sayfalarının giriş yapılmadan önce göstereceği bir
metin belirler — bir aydınlatma metni ya da IEC 62443 (SR 1.12) ve NIST SP 800-53'ün (AC-8)
istediği sistem kullanım uyarısı — ve metnin tamamına isteğe bağlı bir http(s) bağlantısı.
Düz metindir (satır sonları korunur, en fazla 2000 karakter, HTML olmaz;
`admin_ui.login_notice`, `admin_ui.login_notice_url`); açık erişimde giriş yapmayan
ziyaretçiler onu üst bardaki *Bilgilendirme* bağlantısında bulur. Değişiklikler denetim
kaydına yazılır (`login_notice_set`). Varsayılan olarak hiçbiri yoktur.

**Yapay zekâ asistanları (MCP):** `/mcp` varsayılan olarak kapalıdır (*Ayarlar → Yapay zekâ
asistanları*, `admin_ui.mcp`; denetim kaydında `mcp_set`). Yalnızca REST API token'larını kabul eder,
oturumu etmez; başka sitelerin sayfalarını (`Origin`, `Sec-Fetch-Site`) ve bu makinenin ya da genel
URL'nin olmayan host adlarını (DNS rebinding) reddeder. Sıradan bir token'la araçları, token'ın
rolüyle, yalnızca okur. Bir cihazın gönderdikleri veri olarak işaretlenir, kaçış dizilerinden ve
görünmez karakterlerden arındırılır; bu, prompt injection riskini azaltır ama bitirmez:
[Yapay zekâ asistanları](ai-assistants.md#kullanmadan-önce).

**Asistan token'ları** (3.14.0; *Ayarlar → Asistan token'ları*), bir asistanın ya da test
düzeneğinin operatör rolü olmadan bir hatta işlem yapabildiği tek token türüdür. Onları MCP'de de
REST API'de de aynı şeyler sınırlar:

- Yalnızca adını verdikleri hatlara ulaşırlar, orada da yalnızca verilen hakları kullanırlar: okuma,
  gönderme, sıfırlama, çalıştırma, yeniden başlatma. Gerisi reddedilir; başkasının hattı, olmayan bir
  hat gibi yanıtlanır.
- Bir şey yapma hakkı her zaman okuma hakkını gerektirir ve önce sorabilir: bir insan gönderilecek
  baytları olduğu gibi, kayıtlı bir dizinin de (kişisel olsa bile) adımlarını ve değerlerini görür, evet
  ya da hayır der. Asistan token'ı hiçbir şeyi onaylayamaz, kendi isteklerini de.
- Ziyaretçilerin operatör olduğu açık erişimde web arayüzüne ulaşan herkes bu izni verebilir, asistanın
  kendi bilgisayarından da. Önce soran bir token oluşturmadan önce girişi zorunlu kılın.
- Kayıtlı dizileri çalıştırma hakkı, dizilerin parametreleri kadar dardır. Her metni kabul eden bir
  parametreyle asistan istediğini yazar (`1; setenv bootcmd …`): ona seçenekler, bir tür ya da bir desen
  verin ([Konsol](console.md)). Değerleri izin istenen kişi görür, denetim kaydında da kalırlar; oraya
  parola yazılmaz.
- Kendiliğinden biterler; oluşturan başka bir süre vermediyse 30 günde. Bir hesaba ait olan, hesap
  silinince, askıya alınınca ya da operatörlükten çıkınca çalışmaz; LDAP ya da SSO hesabınınki, hesap 30
  gün oturum açmazsa beklemeye geçer (`assistant_token_idle_days`; `0`: hiçbir zaman).
- REST API üzerinden oluşturulan, onu oluşturan token'la birlikte iptal edilir: bir hesabın erişim
  token'ı, adlı bir token ya da ana token.
- Hatta yazan ya da işlem yapan bir insan hattı onlardan alır, orada verilmiş izinler de biter. Başka
  birinin başlattığı bir iş sonuna kadar sürer; onay bunu değiştirmez.
  Operatörler bir hattı onlara kapatabilir ya da hepsini tek tıkla duraklatabilir; ikisi de yeniden
  başlatmadan sonra sürer. Bir token'daki her değişiklik onun o an yaptığını bitirir.
- Adminler herkesinkini görür, duraklatır, iptal eder; bu türü bütünüyle de kapatabilir
  (`"assistant_tokens_enabled": false`). Token'ların yalnızca SHA-256 özeti tutulur
  (`config.json`'da `assistant_tokens`). Bir yedek onları yalnızca hesaplarla birlikte geri getirir,
  önizlemesi de onları listeler; şu an duraklatılmış olan duraklatılmış kalır. 3.14.0 öncesi bir
  sürüm onları yok sayar ve dosyayı yazınca atar.
- Denetim kaydında bir token'daki her değişiklik (`assistant_token_create`, `_edit`, `_pause`,
  `_resume`, `_revoke`), her işlem ve her onay bulunur; bir token'ın dakikada 60 kaydı aşanları tek
  kayıtta toplanır (`assistant_actions`).

Bir eşlemenin TCP portunu bunlar sınırlamaz: porta ulaşan herkes onu kullanabilir; bu yüzden **İzin
verilen istemci IP’leri**'ni girin. Dahası [güvene kalanlar](ai-lab.md#güvene-kalanlar) bölümünde.

LDAP ve SSO hesaplarının sıradan erişim token'ları da aynı biçimde beklemeye geçebilir: *Ayarlar →
Erişim token'ları*, `personal_token_idle_days`; varsayılan olarak kapalıdır (`0`).

**Başka sitelerden gelen istekler:** tarayıcı bir değişikliği (web arayüzüne giden her
POST, PUT, PATCH ya da DELETE) başka bir sitenin sayfasının gönderdiğini söylüyorsa istek
403 ile reddedilir: `Sec-Fetch-Site` `same-origin` (ya da adres çubuğuna yazılınca gelen
`none`) değilse ya da `Origin` arayüze gelinen
adres değilse — aynı host'un başka bir portu ve kardeş bir alt alan adı da başka site
sayılır. Bu, CSRF token'ına ek bir kontroldür; token her giriş ve çıkıştan sonra yenilenir
ve oturum kadar geçerli kalır. Ters proxy arkasında proxy, tarayıcının kullandığı adresi
port dahil `Host` ya da `X-Forwarded-Host` olarak iletmeli ya da bu adres genel URL olmalıdır
(Ayarlar → Reverse proxy); all.log reddedilen `Origin`'i ve arayüzün gördüğü adresi yazar.
`Origin` başlığı göndermeyen betikler, REST API ve cluster eşleri bundan etkilenmez.

**Ters proxy arkasında:** konsol ve hex görünümü WebSocket'leri de aynı şekilde denetlenir:
tarayıcının el sıkışması, bu arayüzün kendi sayfasından geldiğini söylüyorsa
(`Sec-Fetch-Site: same-origin`, HTTPS'te gönderilir) ya da `Origin`'i port dahil `Host`,
`X-Forwarded-Host` veya `Forwarded: host=` içindeki adresse ya da genel URL ise kabul edilir.
Bu yüzden proxy tarayıcının adresini iletmeli — nginx'te `proxy_set_header Host $http_host;`,
Apache'de `ProxyPreserveHost On`, IIS ARR'de `preserveHostHeader` (Caddy ve Traefik bunu zaten
yapar) — ve WebSocket yükseltmesini geçirmelidir; düz HTTP'de (`localhost` dışında)
tarayıcılar `Sec-Fetch-Site` göndermediği için orada yalnızca adres belirleyicidir. all.log reddedilen `Origin`'i ve
arayüzün gördüğü adresleri dakikada en fazla bir kez yazar. Gerisi **Ayarlar → Reverse
proxy**'de: **genel URL** (kullanıcıların açtığı adres; origin'i arayüzün kendi adresi
sayılır, boş bir SSO redirect URI'si ondan oluşturulur, bildirimler ona bağlantı verir ve
içindeki bir yol — `https://gw.example.com/ser2netweb` — arayüzü o yolun altında da sunar,
oradaki cookie'ler ayrıdır; `/` doğrudan erişimde çalışmaya devam eder), **güvenilen
proxy'ler** (`X-Forwarded-For` ve `X-Forwarded-Proto` yalnızca onlardan gelince dikkate
alınır — varsayılan olarak hiçbiri; 2.8.1'e kadar `127.0.0.1` / `::1`'den gelen her bağlantıya
güveniliyordu) ve proxy üzerinden HSTS (varsayılan kapalı). Tarayıcı HTTPS kullandığında
cookie'ler Secure olur; `X-Forwarded-Proto: https` gönderen bir TLS proxy arkasında da.
`SER2NETWEB_PUBLIC_URL` / `SER2NETWEB_TRUSTED_PROXIES` bunları bir çalıştırma için ayarlar;
`FORWARDED_ALLOW_IPS` çalışmaya devam eder. nginx, Apache, Caddy, Traefik ve IIS örnekleri ve
bir şey eksik olduğunda all.log'un ne yazdığı:
[docs/tr/REVERSE-PROXY.md](../REVERSE-PROXY.md).

**Parolalar:** yerel hesapların parolaları scrypt hash'i olarak saklanır (N=2^14, r=8, p=5,
OWASP'ın en düşük önerisi; hash maliyetini kendisi taşır, böylece maliyet ileride
artırılabilir). 2.8.1 ya da daha eski bir sürümün yaptığı hash çalışmaya devam eder ve o
hesabın bir sonraki girişinde bugünkü maliyetle yenilenir (oturumları sürer; `config.json`
kaydedilir ve her kayıtta olduğu gibi `backups/`'ta tutulur). Parolalar Unicode NFKC olarak karşılaştırılır:
aksanı tek karakter ya da iki karakter olan bir harf (macOS'tan ya da bir PDF'ten
yapıştırılan metin), bölünmez boşlukla normal boşluk, tam genişlikli karakterler aynı
parolayı verir. Dizine (LDAP) parola yazıldığı gibi gider. **2.8.1'e ya da daha eski bir
sürüme dönerken:** o sürümler 2.9'un yaptığı hash'leri okuyamaz, yani 2.9 altında giriş
yapmış ya da parolası belirlenmiş bir hesap orada giriş yapamaz: `ser2netweb --set-password AD` ile (2.8.1) yeni parola verin; böyle
bir komutu olmayan 2.8.0 ve öncesinde `backups/` içinden yükseltmeden önceki bir
`config.json`'u geri koyun.

**Oturumlar:** oturum olmadan açılan bir sayfa giriş sayfasına, girişten sonra da o sayfaya
geri gider (`/login?next=<sayfa>`); `/metrics` bunu bir tarayıcı için yapar, bir scraper'a
`401` döner. Çıkış yapınca o oturum sunucuda da biter (çerezin bir kopyası da artık
çalışmaz). **Ayarlar → Kullanıcılar**'da admin bir kullanıcının tüm oturumlarını kapatabilir
ya da yerel bir kullanıcıya yeni parola verebilir (bu da oturumlarını kapatır); herkes
*Diğer oturumlarımı kapat* ile kendi diğer oturumlarını kapatabilir. **Ayarlar → Web arayüzü
erişimi → Herkesin oturumunu kapat** yeni bir oturum anahtarı üretip tüm oturumları bir anda
kapatır (düğmeye basan admin o tarayıcıda yeniden giriş yapmış olur); `config.json`'un ya da bir yedeğin kopyası sızmış
olabilirse bunu kullanın (indirilen yedeklerde anahtar yer almaz). LDAP ya da OIDC
kapalıyken o hesapların oturumları geçersizdir. Tarayıcılar çerezleri porta göre değil host
adına göre tutar; bu yüzden 8080 dışındaki bir portta arayüzün çerez adlarına portun bir
etiketi eklenir (`ser2net_session_1a2b3c4d`), HTTPS'te de `__Host-` öneki: aynı host adıyla
farklı portlardan açılan kurulumlar (yan yana servisler, container'lar, `localhost`'a SSH
tünelleri, filo görünümündeki *Aç* bağlantısıyla aynı adresteki bir eş) birbirinin
oturumunu kapatmaz, aynı adın `https://` adresinden sonra `http://` adresi de çalışır.
2.9'dan önceki girişler geçerli kalır.

**Başarısız girişler** adres başına 5 dakikada 8 (bir IPv6 adresi /64'üyle sayılır; reverse
proxy arkasında proxy güvenilen bir proxy ise her istemcinin kendi adresiyle, değilse tüm
istemcilerin paylaştığı proxy adresiyle), kullanıcı adı başına da hangi
adresten gelirse gelsin ve büyük/küçük harf fark etmeksizin 15 dakikada 10 ile sınırlıdır;
sınırı aşan adres ya da ad, en eski başarısız denemeleri bu süreden eskiyene kadar HTTP 429
alır. Hiçbir şey kalıcı olarak kilitlenmez; LDAP'ta dizine de daha sık sorulmaz, böylece bu
denemeler dizinin kendi hesap kilitleme eşiğinin altında kalır. *Parolanı değiştir* ve
*İki adımlı giriş* bölümlerinde yanlış girilen mevcut parola da hesabın adına sayılır,
all.log'a ve denetim kaydına (`password_change_failed`, `totp_failed`) yazılır. Kimlik
sağlayıcıdan dönüp başarısız olan SSO girişleri de adres başına, parola girişlerinden ayrı
olarak ve aynı sınırla sayılır; başarılı bir SSO girişi bu sınıra takılmaz. Parola
kontrolleri aynı anda en çok iki, dizin ve SSO girişleri dörder tane çalışır; çok
sayıda istek bekliyorsa yeni bir giriş denenmeden HTTP 429 (*Aynı anda çok fazla giriş
deneniyor*) alır. Yerel hesabı olmayan bir adın reddedilmesi de yanlış bir parola kadar
sürer. all.log her başarısız giriş için bir satır tutar, denetim kaydı da bunları kaydeder;
hiçbir hesaba ait olmayan bir kullanıcı adı yazıldığı gibi değil
`(unknown user)` olarak kaydedilir (yanlış alana yazılmış bir parola olabilir). 10 dakikada 20'yi aşan başarısız girişleri denetim kaydı yalnızca sayar ve o 10
dakikanın sonunda tek bir kayıtta toplar; böylece bir deneme seli diğer kayıtları dışarı
itemez. Bir eşlemenin konsolunu ya da hex görünümünü açmak, hesap (açık erişimde: adres),
eşleme ve tür başına 5 dakikada bir kez kaydedilir; 10 dakikada en çok 50 böyle kayıt yazılır,
fazlası aynı şekilde toplanır (all.log her biri için bir satır tutar). Hesap (açık erişimde:
adres) ve eşleme başına aynı anda en çok 4 konsol ve hex görünümü (birlikte) açık olabilir;
eşleme başına 16, toplam 64. Trafiği atılırken 30 saniye hiçbir şey almayan biri kapatılır.
Konsolun WebSocket'i neden kapandığını söyler (sayfa da gösterir): `1013` çok fazla açık,
`4001` eşleme durdu ya da yeniden başladı (sayfa yeniden bağlanır), `4002` çıkış yapıldı ya da
erişim değişti, `4003` 30 sn hiçbir şey almadı, `4004` eşleme silindi, `1008` en başta
reddedildi (oturum yok ya da başka bir sitenin sayfası). Cihaza yazan bir
konsolun kapanışı da kaydedilir (`console_close`, bayt sayısıyla; yazılanın kendisi asla).
Başarısız bir SSO girişi (kimlik sağlayıcı reddetti, yanıtı doğrulanamadı ya da grupları bir rol
vermiyor) kısa bir nedenle `oidc_login_failed` olarak kaydedilir ve yerel ya da LDAP girişi gibi
bildirilir; aynı sınır geçerlidir. Token'ı yüzünden reddedilen bir REST API isteği (token yok,
yanlış ya da süresi dolmuş) adres başına dakikada bir kez `api_auth_failed` olarak kaydedilir
(sonraki kayıt aradakilerin sayısını söyler), 10 dakikada en çok 20 kez. Sayfaya ulaşmadan
reddedilen bir istek (oturum yok, CSRF kontrolü başarısız, oturumsuz bir WebSocket) adres
ve yanıt başına dakikada bir all.log satırı alır, sonraki satır aradaki sayıyı söyler; başka
bir siteden gelen WebSocket'ler toplamda dakikada bir satır alır. Bu kayıtlar ve konsol
sınırları bir adresi olduğu gibi sayar; bağlantı, el sıkışma ve giriş sınırları bir IPv6
/64'ünü tek adres sayar. Adlardaki satır sonları ve diğer kontrol karakterleri (bir eşleme adı, dizinden
gelen bir kullanıcı adı) all.log'a, stdout'a, eşleme log'larına, denetim kaydına ve bildirim
başlıklarına boşluk olarak yazılır; böylece kendi başına bir satır başlatamazlar. 256
karakterden uzun adlar denenmez. İstek gövdeleri de sınırlıdır: giriş, iki adımlı giriş,
kurulum ve çıkış formları 64 KB, yapılandırma içe aktarma (form ya da REST API) 16 MB, bir
CAN veritabanı ya da çerçeveleri alınacak bir CAN log'u 16 MB, konsoldan gönderilecek bir
dosya (XMODEM / YMODEM) 64 MB, oynatılacak bir CAN log'u 256 MB, bir küme düğümünün isteği
1 MB, diğerlerinin çoğu (formlar, REST API) 2 MB, gövdesi kısa olan birkaçı daha az; daha
büyüğü HTTP 413 alır. Kendi gövde sınırı olan bir reverse proxy bunları geçirmelidir.

**LDAP / OIDC grupları → roller:** bir grup ayarı (admin / operator / viewer grubu) tek bir
grubu adlandırır ve yalnızca o grubun adının tamamıyla eşleşir, asla bir parçasıyla değil.
LDAP'ta bu grubun adı (CN'i, ör. `ser2netweb-admins`), DN'inin baş kısmı
(`cn=ser2netweb-admins,ou=groups`) ya da tam DN'idir; OIDC'de sağlayıcının gönderdiği değer
ya da onun son parçasıdır (`ser2netweb-admins`, Keycloak'un `/team/ser2netweb-admins` değeriyle
ve `CORP\ser2netweb-admins` ile eşleşir). Büyük/küçük harf fark etmez, Türkçe İ/I/ı/i dahil
(`Bilgi İşlem` = `BİLGİ İŞLEM`). Bir grubun adının yalnızca bir parçası olan ayar
(`ser2netweb-admins` için `admins` ya da DN'indeki yalnızca bir OU) rol vermez: o kullanıcı
giriş yaptığında all.log'a ayarı ve grubu belirten bir WARNING yazılır, Ayarlar da o bölümü
kaydedene kadar bunu gösterir. Admin'leriniz yalnızca böyle bir gruptan geliyorsa
`ser2netweb --set-password AD` ile oluşturulan yerel bir admin'le girin (aşağıya bakın) ve
ayarı düzeltin. Grupları artık rol vermeyen bir dizin kullanıcısının bir sonraki girişi,
hâlâ açık olan oturumlarını da kapatır. SSO'da *İzin verilen alan adları* ve *Zorunlu
claim'ler*, gruplardan ve varsayılan rolden önce, kimlerin hiç girebileceğini sınırlayabilir
([Kimler girebilir](../SSO.md#kimler-girebilir)). `{username}@corp.local` ya da `CORP\{username}`
ile AD doğrudan bind'de, grupları okumak için hesap kullanıcı arama tabanında (boşsa
kendi domain'inin tamamında) userPrincipalName / sAMAccountName ile bulunur; *İç içe
grupları da say* (yalnızca AD) kullanıcının başka gruplar üzerinden üyesi olduğu grupları
da ekler.

**LDAP / OIDC hesapları:** dizinden (LDAP) ya da kimlik sağlayıcıdan (OIDC) ilk kez giriş
yapan kişiye burada parolasız bir hesap açılır; rolü her girişte gruplarından yeniden
belirlenir — son admin rolünü elinden alsa bile (all.log o zaman uyarır; `ser2netweb
--set-password AD` yerel bir admin oluşturur). Yerel hesaplar önce gelir: adı (büyük/küçük
harf fark etmeksizin) bir yerel hesabın adı olan bir LDAP/OIDC girişi reddedilir, all.log'a
ve denetim kaydına (`ldap_login_denied` / `oidc_login_denied`) yazılır; böyle bir giriş
yerel hesabı asla devralmaz, SSO hesabına çevirmez ya da rolünü düşürmez. Birini yerel
hesaptan SSO'ya taşımak için önce yerel hesabını silin (başka bir admin kalmalı). LDAP ile
OIDC arasında da aynısı geçerli: öbür yöntemin bir hesabının adıyla yapılan giriş reddedilir
(ikisi farklı kişiler olabilir); kişiyi taşımak için o hesabı silin. Dizinler
gibi ser2netweb de LDAP adlarında büyük/küçük harfe bakmaz (Türkçe İ/ı dahil): `hkilic`,
`Hkilic` ve `HKILIC` tek hesaptır; eski sürümlerin her yazılış için açtığı hesaplar o
kişinin bir sonraki girişinde birleşir (diğer yazılışların oturumları kapanır), *Oturumları
kapat* ve *Sil* hepsine uygulanır. OIDC adları birebir karşılaştırılır. Yeni bir yerel
hesabın adı mevcut bir adla yalnızca büyük/küçük harfte ayrılamaz. LDAP/OIDC adı
yazdırılabilir her metin olabilir (`CORP\jdoe`, `jdoe@corp.local`, `/` ya da `#` içeren
adlar; bu hesaplar da Kullanıcılar panelinden kapatılıp silinebilir); denetim karakteri ya
da görünmez karakter içeren, 255 karakterden uzun ya da parantez içindeki bir adla giriş
reddedilir (nedeni all.log'da).

**Kullanılmayan LDAP / OIDC hesapları:** **Ayarlar → Kullanıcılar** her hesabın son girişini
gösterir (denetim kaydından ve o andan sonraki girişlerden; config.json'a yazılmaz).
Kullanılmayan LDAP/OIDC hesaplarının kaldırılması **varsayılan olarak kapalıdır**: giriş
yapmayı bırakan bir hesap, siz silene kadar kalır. Açmak için aynı yerde *Giriş yapılmayan
LDAP / OIDC hesaplarını kaldırma süresi (gün)* değerini girin (`external_users_expire_days`:
30–3650 gün; 0 = kapalı): o kadar süredir giriş yapmamış LDAP/OIDC hesapları o zaman hemen,
açılışta ve her saat kaldırılır, her biri all.log'a ve denetim kaydına (`user_expired`)
yazılır. Admin'ler, yerel hesaplar ve son kalan hesaplar hiçbir zaman kaldırılmaz; denetim
kaydında hiç girişi olmayan bir hesap ise ancak kayıt o türden girişler için o kadar geriye
gidiyorsa kaldırılır. Bir LDAP/OIDC hesabının silinmesi ya da kaldırılması oturumlarını
hemen kapatır, ama erişime dizin karar verir: eşlenen bir grup ya da varsayılan rol geçerli
oldukça kişinin bir sonraki girişi yeni bir hesap oluşturur.

**OIDC (SSO):** kod isteği PKCE (S256) taşır. Sağlayıcının keşif belgesinde verdiği tüm
adresler (yetkilendirme, token, JWKS) ve yoldaki yönlendirmeler https:// olmalıdır (http://
yalnızca bu makinenin loopback adresine): TLS sonlandıran bir proxy arkasındaki Keycloak
http:// adresler bildirirse SSO girişi reddedilir ve all.log nedenini yazar (Keycloak'ın
proxy / frontend URL ayarlarını düzeltin), çünkü client secret, kod ve imza anahtarları açık
metin giderdi. Sağlayıcı kod yerine bir hatayla dönerse (ör. kullanıcı uygulamaya atanmamış:
`access_denied`) hata ve açıklaması all.log'a yazılır, kullanıcı hata koduna göre bir mesaj
görür; token endpoint'inin hata yanıtları da loglanır. Sağlayıcının doğrulanmamış dediği
(`email_verified: false`) bir e-posta adresi kullanıcı adı olamaz. Keşif belgesindeki issuer
yapılandırılandan farklıysa all.log bir kez uyarır. id_token'ın zamanları (iat / nbf / exp)
2 dakikalık saat farkıyla kabul edilir: bu sunucunun ve sağlayıcının saatlerini senkron tutun
(NTP); bir token zamanı yüzünden reddedilirse all.log bu sunucunun saatinin sağlayıcınınkinden
kaç saniye geri ya da ileri olduğunu yazar.

**SSO redirect URI'si:** **Ayarlar → Tek oturum açma (OIDC)**, sağlayıcıya kaydedilecek
redirect URI'yi gösterir: girilen *Redirect URI*'yi ya da alan boşsa genel URL ayarlıyken
ondan (`<genel URL>/auth/oidc/callback`, Ayarlar → Reverse proxy), değilse sayfanın
isteğinden oluşturulanı (`X-Forwarded-Proto` ya da isteğin şeması, `X-Forwarded-Host` ya da
`Host` — bir listeden ilki —, ardından `/auth/oidc/callback`; `Forwarded` ve
`X-Forwarded-Port` okunmaz, böylece çalışan kurulumların kaydettiği adres değişmez). Bu
adres loopback dışı bir host için http:// ise ya da tarayıcının adresinden farklıysa (arada
adresi değiştiren bir reverse proxy varsa) sayfa uyarır ve tarayıcının adresine göre değeri
gösterir; o değeri *Redirect URI* alanına girin. Her SSO girişinin başlangıcı gönderilen
redirect URI'yi all.log'a yazar.

**TLS üzerinden LDAP (LDAPS / StartTLS):** dizin sunucusunun sertifikası denetlenir.
Sertifika sistemin güvendiği bir CA'dan gelmeli (Linux / Docker: CA paketi; Windows: sertifika
deposu, domain üyesi bir makinede AD CA'sı genellikle zaten oradadır) ve sunucu URI'sindeki
host adını içermelidir: sertifikanın verildiği adı kullanın (`ldaps://dc01.corp.local`; IP
adresini yalnızca sertifika o adresi içeriyorsa). Kendi CA'nız (Active Directory Certificate
Services) ya da self-signed bir sertifika için **Ayarlar → LDAP / Active Directory → CA
sertifika dosyası**'na o CA'nın sertifikasını tam yoluyla girin: PEM ya da Windows'un dışa
aktardığı DER (Docker: dosyayı `/data` volume'una koyup `/data/corp-ca.pem` girin; bir
eşlemenin TLS dosyalarının aksine göreli bir yol veri klasöründe aranmaz); o zaman yalnızca bu dosyadaki sertifikalara güvenilir. Kabul edilmeyen bir
sertifika, nedeni ve ne ayarlanacağıyla all.log'a yazılır, Ayarlar da gösterir; o bağlantı
üzerinden hiçbir şey gönderilmez. *Sunucu sertifikasını denetleme* denetimi kapatır, bu
güvensizdir: ser2netweb ile dizin arasındaki ağdaki herkes parolaları okuyup herhangi biri olarak
giriş yapabilir. Kapalıyken, ayrıca parolalar şifrelenmeden gidiyorsa (StartTLS olmadan
`ldap://`) Ayarlar ve açılış logu uyarır. TLS üzerinden ser2netweb başka bir sunucuya
yönlendirmeyi (referral) izlemez (o sunucunun sertifikası denetlenmeden kalırdı): URI'yi
kullanıcıları ve gruplarını tutan bir sunucuya yöneltin. **2.8.0 ya da daha eski bir
sürümden yükseltince**, sertifikaya güvenilmiyorsa LDAP girişi durur: CA sertifika dosyasını ayarlayın
(yerel hesaplar çalışmaya devam eder; yerel admin yoksa `ser2netweb --set-password AD` ile bir
tane oluşturun).

**İki adımlı giriş (TOTP):** bir hesap açmadıkça kapalıdır. Yerel bir hesap onu **Ayarlar →
İki adımlı giriş**'ten kurar: orada gösterilen anahtarı bir doğrulama uygulamasına (Google ya
da Microsoft Authenticator, Aegis, FreeOTP, KeePassXC, … — elle yazarak ya da `otpauth://`
bağlantısını yapıştırarak veya herhangi bir QR oluşturucuyla QR koda çevirerek; ser2netweb bunun
için bağımlılık eklemez) ekler ve bir kod ile parolasıyla onaylar. Bundan sonra giriş için
parola ve uygulamanın 6 haneli kodu gerekir; hesabın diğer oturumları o anda kapanır. Bir kod
kendi 30 saniyelik adımında ve bir adım öncesi/sonrasında (biraz kaymış bir saat için) ve
yalnızca bir kez kabul edilir; yanlış kodlar yanlış parolalarla birlikte adres başına sayılır,
bir hesap için 5 dakikada beş yanlış kod onu bir süre kilitler. Kodlar saate göre değişir:
sunucunun saatini doğru tutun (NTP). Kapatmak için parola ve bir kod gerekir. **Doğrulama
uygulaması kayboldu:** bir admin **Ayarlar → Kullanıcılar**'dan o hesap için kapatır (*2FA'yı
kapat*, hesabın oturumlarını da kapatır); tek admin için sunucuda `ser2netweb --set-password AD`
yeni bir parola verir ve onu kapatır (aşağıya bakın). LDAP ve OIDC hesapları ikinci adımı
dizinden ya da kimlik sağlayıcıdan alır: MFA bugün de onu zorunlu kılan bir IdP (Keycloak,
Entra ID, Google, …) ile OIDC üzerinden ya da arayüzün önünde kimlik doğrulayan bir reverse
proxy ile mümkündür. REST API token'ları, cluster anahtarı ve parolasız erişim bundan
etkilenmez. Gizli anahtar `config.json`'da tutulur (`users[].totp_secret`, yalnızca açıkken);
2.8 ve öncesi onu atar, hesap o zaman yalnızca parolasıyla giriş yapar.

**Parola unutuldu, giriş yapılamıyor, tarayıcı yok (hesap kurtarma):**
`ser2netweb --set-password AD`, yerel `AD` hesabına yeni parola verir (terminalde iki kez
sorulur; pipe ile verilirse stdin'in ilk satırı okunur), iki adımlı girişini kapatır
(kaybolan doğrulama uygulaması için) ve o hesabın tüm oturumlarını kapatır. Henüz olmayan bir ad **admin** olarak oluşturulur; tek admin bir LDAP/OIDC hesabıysa
ve dizine ulaşılamıyorsa geri dönüş yolu budur. `ser2netweb --sign-out-all` web arayüzündeki
tüm oturumları kapatır. İkisi de ser2netweb dururken de çalışırken de çalışır: çalışan örnek
değişikliği hemen uygular, yeniden başlatmak gerekmez. Yapılandırmada başka hiçbir şey
değişmez, önceki `config.json` `backups/` içinde kalır, işlem denetim kaydına yazılır, gizli
hiçbir şey ekrana ya da loga yazılmaz. Servisle aynı `--data-dir`'i kullanın ve komutu
ser2netweb'in çalıştığı hesapla çalıştırın (root ile çalıştırılırsa kendiliğinden veri dizininin
sahibine geçer):

| Kurulum | Komut |
|---|---|
| kaynak / Linux binary (systemd) | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --data-dir /opt/ser2netweb/data --set-password admin` (`ser2netweb-standalone.service` ile binary: `sudo -u ser2netweb /usr/local/bin/ser2netweb --data-dir /var/lib/ser2netweb --set-password admin`; elle başlatılan: `./ser2netweb-linux-x64 --set-password admin`; henüz taşınmamış bir 2.9.x kurulumu: aynısı `ser2net` ile) |
| Windows (yönetici komut istemi; servis çalışırken de) | `ser2netweb-windows-x64.exe --data-dir C:\ProgramData\ser2netweb --set-password admin` (servisin veri klasörü: `sc qc ser2netweb` gösterir) |
| bir `ser2netweb@.service` örneği | `sudo -u ser2netweb python3 /opt/ser2netweb/ser2netweb.py --no-bootstrap --data-dir /var/lib/ser2netweb/<ad> --set-password admin` |
| Docker | `docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin` (container'ın adı; 2.9.x'in compose dosyası ona `ser2net` diyordu) |

**Tarayıcısız ilk admin:** ilk açılıştan önce `ser2netweb --set-password admin` çalıştırın
(systemd altındaki bir kaynak kurulumda servisin `data/`'yı oluşturan ilk açılışından sonra;
`config.json`'u oluşturur; `--reconfigure` ya da `SER2NETWEB_BIND_IP` aksini söylemedikçe
arayüz `127.0.0.1:8080`'de dinler) ya da Docker'da `SER2NETWEB_ADMIN_PASSWORD_FILE`'ı parolayı
içeren bir dosyaya (Docker secret) yönlendirin; ad için `SER2NETWEB_ADMIN_USER` (varsayılan
`admin`). Değişken yalnızca hiç hesap yokken kullanılır, sonraki açılışlar onu yok sayar.

---

**Sonraki:** [LAN cluster](cluster.md) · **İlgili:** [LDAP / AD ve OIDC ile giriş](../SSO.md) · [Reverse proxy](../REVERSE-PROXY.md) · [Kişisel veriler](../PRIVACY.md)
