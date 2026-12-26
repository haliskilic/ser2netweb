**🌐 [Türkçe](SSO.md) · [English](../SSO.md)**

# LDAP / Active Directory ya da OpenID Connect ile giriş

ser2netweb kendi hesaplarının yanında kullanıcıların bir dizine (**Ayarlar → LDAP / Active
Directory**, isteğe bağlı `ldap3` paketini ister) ya da bir kimlik sağlayıcıya
(**Ayarlar → Tek oturum açma (OIDC)**, `authlib` ister) karşı giriş yapmasına izin verebilir.
İkisi de standalone çalıştırılabilir dosyalarda ve Docker imajında vardır. Rolü (admin,
operator, viewer) kullanıcının grupları belirler; yerel hesaplar onların yanında çalışmaya
devam eder ve iki adımlı giriş yalnızca yerel hesaplar için geçerlidir.

Her dizin ya da SSO kullanıcısına o adla bir *gölge hesap* açılır (parolasız, rolü her girişte
yenilenir); Kullanıcılar paneli onları böyle gösterir. Bir giriş hiçbir zaman başka türden bir
hesabı devralmaz: bir yerel hesabın (ya da diğer yöntemin bir hesabının) adı, büyük/küçük harf
fark etmeksizin aynıysa giriş reddedilir ve loglanır. Dizine ulaşılamazsa diye yerel bir admin
hesabı tutun; `ser2netweb --set-password NAME` çevrim dışı bir tane oluşturur.

## Gruplar ve roller

**Admin grubu**, **Operator grubu** ve **Viewer grubu** ayarlarının her biri tek bir grubu
adlandırır; kullanıcının içinde olduğu en yüksek olanı rolü verir, yoksa **Varsayılan rol** (*— girişi
reddet —*: reddedilir). Bir grup ayarı yalnızca bir grup adının tamamıyla, büyük/küçük harf
fark etmeksizin (Türkçe İ/ı da) eşleşir:

- grubun kendi adı: bir DN'in CN'i (`ser2netweb-admins`,
  `CN=ser2netweb-admins,OU=Groups,DC=example,DC=com` ile eşleşir), bir yolun son parçası
  (Keycloak'un `/team/ser2netweb-admins`'i) ya da `DOMAIN\`'den sonraki kısım;
- tam DN ya da onun baştaki RDN'leri (`cn=ser2netweb-admins,ou=groups`);
- sağlayıcının gönderdiği haliyle değerin tamamı (bir Entra ID grubunun Object ID'si).

Bir adın bir parçası eşleşmez (`admins`, `ser2netweb-admins` ya da `Domain Admins` ile
eşleşmez). 2.8.0 ve öncesi bir grup adının içindeki herhangi bir metinle eşleşiyordu: yalnızca
bu şekilde eşleşen bir ayar, kullanıcının girişinde `WARNING` olarak loglanır ve Ayarlar'da,
yerine girilecek değerle birlikte gösterilir.

## LDAP / Active Directory

| Alan | Active Directory | OpenLDAP ve diğerleri |
|---|---|---|
| **Sunucu URI'si** | `ldaps://dc1.example.com:636` | `ldaps://ldap.example.com` |
| **Kullanıcı DN şablonu** (doğrudan bind) | `{username}@example.com` ya da `EXAMPLE\{username}` | `uid={username},ou=people,dc=example,dc=com` |
| ya da **Bind DN** + **Bind parolası**, **Kullanıcı arama tabanı**, **Kullanıcı arama filtresi** (search + bind) | `cn=svc-ser2netweb,ou=service,dc=example,dc=com`, `dc=example,dc=com`, `(sAMAccountName={username})` | `cn=reader,dc=example,dc=com`, `ou=people,dc=example,dc=com`, `(uid={username})` |
| **Grup özniteliği** | `memberOf` | `memberOf` (`memberof` overlay'i) |
| **İç içe grupları da say** | başka gruplar üzerinden üye olunan gruplar (`LDAP_MATCHING_RULE_IN_CHAIN`) | — |

- **Doğrudan bind** kullanıcının kendi adı ve parolasıyla bind eder. Bir AD giriş adıyla
  (`user@domain`, `DOMAIN\user`) ser2netweb ardından grupları okumak için kullanıcıyı arar
  (`userPrincipalName` ile ya da o domain'de `sAMAccountName` ile): ayarlıysa kullanıcı arama
  tabanının altında, değilse sunucunun adını verdiği domain'de.
- **Search + bind** servis hesabıyla bind eder, kullanıcıyı filtreyle bulur, sonra parolayı
  kullanıcının DN'iyle yapılan ikinci bir bind ile denetler.
- **TLS:** `ldaps://` ya da **StartTLS** sunucunun sertifikasını ve host adını sistemin güvendiği
  CA'lara ya da yalnızca **CA sertifika dosyası**'ndakilere (PEM ya da Windows'un dışa
  aktardığı DER; tam yolunu girin, Docker'da örneğin `/data/corp-ca.pem`) göre denetler.
  **Sunucu sertifikasını denetleme** bunu kapatır (sayfada bir uyarı kalır).
  StartTLS'siz düz `ldap://` parolaları şifrelenmeden gönderir (bu da uyarılır).
  Sunucuyu `ldap://` ya da `ldaps://` ile girin: ikisi de yazılmadığında `ldaps` ile başlayan
  bir ada (`ldapserver.example.com` da buna girer) `ldaps://` gibi bağlanılır.
- Kullanıcının grupları okunamadığında (örneğin dizin aramaya yanıt vermediğinde) grupları
  kaybettiği varsayılmaz: rol vermeyecek ya da hesabın rolünden daha düşük bir rol verecek
  giriş kendi mesajıyla reddedilir; hesap ve açık oturumları olduğu gibi kalır.
- Başarısız bir bind, bulunamayan bir kullanıcı, reddedilen bir sertifika ve hiçbiri
  eşleşmediğinde kullanıcının hangi gruplarda olduğu `all.log`'a yazılır (`LDAP login denied for 'name': no group setting
  matches their groups: …`); parola hiçbir zaman loglanmaz.

## OpenID Connect

1. ser2netweb'i sağlayıcıda gizli (confidential) bir web istemcisi olarak kaydedin
   (authorization code akışı). **Kimlik sağlayıcıya kaydedilecek redirect URI** OIDC panelinin
   üstünde gösterilir: `https://ser2netweb.example.com/auth/oidc/callback`. Bir reverse proxy
   arkasında onu **Redirect URI**'ye girin ya da **Ayarlar → Reverse proxy → Genel URL**'yi
   ayarlayın (redirect URI o zaman ondan oluşturulur); sağlayıcıların çoğu `http://`'yi
   yalnızca `localhost` için kabul eder.
2. **Issuer URL'si**, **Client ID** ve **Client secret** alanlarını doldurun.
   Sağlayıcının keşif belgesinin (discovery document) verdiği her adres `https://` (ya da bu
   makinenin loopback adresine `http://`) olmalıdır.
3. **Kullanıcı adı claim'i** (varsayılan `preferred_username`; yoksa `email`, sonra `sub`
   denenir; sağlayıcının `email_verified: false` diye işaretlediği bir e-posta adresi kimseyi adlandırmaz)
   ve **Grup/rol claim'i** (varsayılan `groups`) ayarlarını seçin.

ser2netweb yalnızca **ID token**'ı okur (imza, issuer, audience, süre sonu ve nonce denetlenir,
iki dakikalık saat farkına izin verilir); userinfo endpoint'ini çağırmaz. Bu yüzden gruplar
**ID token'ın üst düzey bir claim'i** olmalıdır: metinlerden oluşan bir liste (ya da tek bir metin).

| Sağlayıcı | Ne ayarlanır |
|---|---|
| **Keycloak** | Issuer `https://keycloak.example.com/realms/main`. Bir *Group Membership* mapper'ı ekleyin (claim `groups`, *Add to ID token* açık; *Full group path* `/team/ser2netweb-admins` verir, grubun kendi adı bununla eşleşir). Realm ve client rolleri iç içedir (`realm_access.roles`) ve okunamaz: onları bir *User Realm Role* mapper'ıyla `roles` gibi düz bir claim'e eşleyin (*Add to ID token* açık) ve onu **Grup/rol claim'i** olarak ayarlayın. |
| **Entra ID** (Azure AD) | Issuer `https://login.microsoftonline.com/<tenant id>/v2.0`. `groups` claim'i (Token configuration → *Add groups claim*) grupların **Object ID**'lerini taşır: grup ayarları olarak ID'leri girin. 200'den fazla grupta olan bir kullanıcı hiç `groups` claim'i almaz: bunun yerine **app role**'leri (App roles, kullanıcılara ya da gruplara atanır) **Grup/rol claim'i** `roles` ile kullanın, grup ayarları olarak da rol değerlerini girin. Kimlerin girebileceğini izin verilen alan adlarıyla değil **Zorunlu claim'ler** `tid=<tenant id>` ile sınırlayın: Entra ID e-posta adreslerini nadiren doğrulanmış diye işaretler. |
| **Google** | Issuer `https://accounts.google.com`. Google grup göndermez; bu yüzden rolü yalnızca **Varsayılan rol** verebilir ve *External* bir OAuth onay ekranıyla her Google hesabı bu rolü alır: **İzin verilen alan adları**'na (aşağıda) Workspace alan adınızı girin ya da *Internal* bir onay ekranı (Google Workspace) veya arada grup ekleyen bir sağlayıcı (Keycloak, Authentik, Dex) kullanın. |
| **Authentik, Okta, Dex, diğerleri** | Sağlayıcının verdiği issuer URL'si; ID token'da bir grup claim'i (Okta: uygulamanın ID token'ında bir *Groups claim* filtresi). |

### Kimler girebilir

İsteğe bağlı iki ayar (3.13.0), rol ne olacak olursa olsun, gruplardan ve varsayılan rolden
önce karar verir:

- **İzin verilen alan adları**: yalnızca bu alan adlarının hesapları (`example.com`;
  büyük/küçük harf fark etmez, alt alan adı ayrı bir alan adıdır; `ß` gibi bir harfi olan,
  kayıtlı olduğu biçimde, `xn--…` olarak girilir). **Google**'da ID token'ın
  `hd` claim'i, yani hesabın Google Workspace kuruluşu sayılır; e-posta adresi sayılmaz, çünkü
  kişisel bir Google hesabının adresi herhangi bir alan adından olabilir. **Diğer tüm
  sağlayıcılarda** `email` claim'inin alan adı, o da yalnızca `email_verified: true` ile sayılır
  (scope `email`).
- **Zorunlu claim'ler**: `claim=değer`, her satıra bir tane; ID token'da **hepsi** üst düzey
  claim olarak ve tam böyle yazılı bulunmalıdır. Liste olan bir claim'de değer listede
  olmalıdır. Örnek: `tid=00001111-aaaa-2222-bbbb-3333cccc4444` (bir Entra ID kiracısı) ya da
  `department=maintenance`.

Eksik bir claim girişi reddeder: kullanıcı *Hesabının burada giriş yapmasına izin verilmiyor*
mesajını görür, `all.log` hangi claim olduğunu söyler (`OIDC login denied for 'name': …`), o
kişinin daha önce açılmış bir hesabı varsa oturumları kapanır ve erişim token'ları askıya alınır.
Ama yeniden giriş yapmayı denemeyen biri ikisini de korur; sahibi henüz bilinmeyen bir hesap da
(aşağıda *Hesap kimin*): kuralları sıkılaştırırken **Kaydederken benimki
dışındaki tüm SSO hesaplarının oturumunu kapat** kutusunu işaretleyin. `config.json`'da adları
`oidc.allowed_domains` ve `oidc.required_claims`'dir; 3.12 ve öncesi bunları tanımaz, bu yüzden
öyle bir sürüme dönmek grupların ve varsayılan rolün izin verdiği herkesi içeri alır.

Sağlayıcı Google'sa, varsayılan rol ayarlıysa ve bu iki ayar da boşsa Ayarlar uyarır.

**Kendinizi dışarıda bırakmayın.** Yerel bir yönetici hesabı yoksa yanlış bir kuralı düzeltebilecek
kimse kalmaz: yeni kuralları kaydetmek o zaman onay ister. Daha iyisi, önce yerel bir yönetici
ekleyin (Ayarlar → Kullanıcılar). Olduysa (`all.log`: `no other admin account can sign in`)
ser2netweb'in çalıştığı bilgisayarda bunu çalıştırın, o yeni yönetici olarak girip kuralları
düzeltin:

```bash
ser2netweb --set-password rescue
```

### Hesap kimin

ser2netweb girişte ID token'ın `sub` değerini, yani sağlayıcının kişiye verdiği kendi kimliğini
hesapla birlikte saklar (3.13.0; `config.json`'da `oidc_sub`, `oidc_from` ve `oidc_url`). Aynı kullanıcı adıyla
başka birinin girişi o zaman, kurallar ve gruplar ne derse desin, reddedilir (*Buradaki … adlı
hesap, kimlik sağlayıcında başka birine ait*) ve hesaba hiçbir şey yapmaz.

- **Sağlayıcı yeniden kuruldu** (örneğin yeniden oluşturulan bir realm) ve herkese başka bir `sub`
  verdi: yöneticilerinki dahil her SSO girişi reddedilir. Ayarlar → Kullanıcılar → **Tüm SSO
  hesaplarına giriş yapanları unut**'u kullanın; tek bir kişi için satırındaki **Giriş yapanı
  unut**'u. Her adla yapılan ilk giriş kaydedilir; hesaplar erişim token'larını ve kayıtlı konsol
  komutlarını korur. Hiçbir yönetici giremiyorsa önce yerel bir tane oluşturun: `ser2netweb
  --set-password rescue` (yukarıda). **Önce** gerçekten aynı kişi olduğunu **kontrol edin**:
  `all.log`, reddedilen bir girişin kayıtlı ve sunulan `sub` değerlerini yazar; bunları
  sağlayıcıdakiyle karşılaştırın. Unutulan bir hesap, kendi kişisi giriş yapana kadar, kuralların ve
  grupların o adla içeri aldığı herkese açıktır: yöneticiler hemen giriş yapsın.
- **Artık başkasının olan bir ad:** hesabı silin. Bu, oturumlarını kapatır, erişim token'larını ve
  kendi kayıtlı konsol komutlarını kalıcı olarak siler; sonraki giriş yeni bir hesap açar.
- **Başka bir issuer ya da client ID:** her hesap, onun adıyla ilk giren kişiye geçer. Bu başka biri
  olabileceği için eski oturumlar kapanır ve hesabın erişim token'ları silinir (denetim kaydında
  `access_token_revoke`); kayıtlı konsol komutları kalır. Adların aynı kişilerin olduğunu
  biliyorsanız, yeni sağlayıcıda kimse giriş yapmadan önce tüm hesaplara giriş yapanları unutun:
  token'lar o zaman kalır.
- 3.13.0'dan önceki hesaplar bir sonraki girişlerinde kaydedilir. O zamana kadar reddedilen bir
  giriş oturumlarını kapatmaz; bu yüzden böyle hesaplar ya da başka bir issuer veya client
  ID'de kaydedilmiş hesaplar varken kuralları değiştirdiğinizde
  **Kaydederken benimki dışındaki tüm SSO hesaplarının oturumunu kapat** işaretlenir.
- 3.12 ya da öncesine dönmek hesapların kime ait olduğunu unutur: sonraki güncellemeden sonra bir
  sonraki girişte yeniden kaydedilir.

### Log ne söyler

Giriş PKCE (S256) gönderir; kod, client secret ve anahtarlar yalnızca `https` üzerinden gider.
Grupları bir rol vermeyen bir kullanıcı *Hesabın bir role eşlenmemiş* mesajını görür;
`all.log` ID token'da hangi grupların olduğunu söyler (`OIDC login denied for 'name': no group
setting matches their groups: …`). Bakılacak diğer satırlar: `OIDC login init` (gönderilen redirect
URI), `OIDC: the identity provider refused the sign-in`, saatler farklıysa bir ipucuyla `OIDC: the ID token was
refused (…)`, `OIDC: nonce mismatch`, `OIDC sign-in
failed: …` (keşif belgesinde bir `http://` adresi).

## Sınırlar

- Tek bir dizin ve tek bir kimlik sağlayıcı; SAML yok, SCIM yok.
- Roller yalnızca girişte yenilenir: bir gruptan çıkarılan kullanıcı, oturumu bitene kadar
  rolünü korur (**Ayarlar → Web arayüzü erişimi → Oturum süresi**; **Herkesin oturumunu
  kapat** tüm oturumları bir anda bitirir).
- Gruplar artık rol vermediği için reddedilen bir giriş, hesabın oturumlarını bitirir ve erişim
  token'larını askıya alır (**Ayarlar → Erişim token'ları** onları işaretler, REST API 401
  yanıtı verir); yeniden rol veren ilk girişte token'lar da yeniden çalışır.
- Başarısız bir dizin ya da SSO girişi, başarısız bir parola girişi gibi kaydedilir: denetim
  kaydına ve işaretliyse *Bu arayüzde başarısız giriş denemesi* bildirimiyle.
