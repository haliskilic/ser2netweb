# Security policy

[English](#english) · [Türkçe](#türkçe)

## English

### Supported versions
Security fixes go into the **latest release** (the newest `vX.Y.Z` on the
[Releases](https://github.com/haliskilic/ser2netweb/releases) page). Please upgrade before
reporting; an upgrade from any 2.x release keeps `config.json` as it is.

### Reporting a vulnerability
**Please don't open a public issue.** Report it privately, either way:
- GitHub: **Security → Report a vulnerability** (private advisory):
  <https://github.com/haliskilic/ser2netweb/security/advisories/new>
- e-mail: **mail@haliskilic.com.tr**

Include the version (`ser2netweb --about`), how it is installed (binary, .deb / .rpm
package, Docker, pip / pipx, Homebrew, AUR, snap, source), the steps to reproduce and the impact you see. You
will get an answer and we will agree on a disclosure date with you; please give a fix
time before going public. Reporters are credited in the release notes unless they prefer
otherwise.

### Scope
In scope: the web UI and its sign-in (local accounts, LDAP, OIDC), roles, CSRF and
session handling, the REST API and its token, the console WebSocket, the LAN cluster
endpoints and key, the data bridges (access lists, TLS), the MQTT / Sparkplug commands of
Modbus mappings, config/backup/trace files, the standalone executables, the Docker image and
the release pipeline. What ser2netweb stores and sends about people, for how long and how to
erase it: [docs/PRIVACY.md](docs/PRIVACY.md).

Not vulnerabilities by themselves: a setting an admin chose deliberately (e.g. login
switched off on a trusted network, plain HTTP, `0.0.0.0` binding), or findings that
need an attacker who already controls the host or the admin account.

### Hardening checklist
See the guide's [**Security**](docs/user-guide/security.md) section: bind the UI to
`127.0.0.1` or enable TLS, keep
login required, give people the least role they need, use access lists on the data
ports, keep the cluster key secret, and let only trusted clients publish to the MQTT
command topics of writable Modbus points (broker ACLs; TLS and credentials for the broker
connection): ser2netweb does not authenticate MQTT commands itself. On a UDP mapping the
access list checks a source address that can be forged: set a reply address, and on
untrusted networks prefer TCP with TLS, or a firewall.

### Stored secrets
`config.json` keeps in plain text what ser2netweb has to use itself: the LDAP bind password,
the OIDC client secret, the SMTP password, the Microsoft 365 app's client secret, the webhook
URL, each mapping's MQTT broker
password and MQTT client key password and those of the CAN buses, the TLS key passwords (a mapping's, the admin UI's),
the cluster key (and, during a planned key change, the previous one), the
session key (`secret_key`) that signs sign-ins, the two-factor sign-in key of each
account that uses it, and the traffic history's archive destinations' credentials
(passwords, SSH private keys and their passphrases, S3 secret keys: `history.archive`), and
the bootloader settings' secrets — a board's autoboot stop string, its Linux login password,
its reset webhook URLs and header line (`bootenv.boards.<id>.credentials`; a 3.7 profile's
own, `bootenv.profiles.<name>.credentials`, stay there unused; a power-on request not
answered yet keeps its webhook's in `bootenv/power-on.json`), and the REST API tokens this
node uses on the remote nodes of *Fleet updates* (`fleet.nodes[].token`). Of
the backup passphrase only the public key it gives is kept: nothing on the node decrypts the
encrypted configuration backups the destinations receive. The authentication key the
passphrase gives is kept there too (`history.archive.backup_secret.auth`): it seals each
backup, so whoever reads a destination can't forge one; the passphrase alone decrypts. Local passwords are scrypt hashes; this node's own REST API tokens are stored
only as hashes. `backups/` holds earlier copies of the file (a
downloaded backup leaves out the session key), and the mappings export (operator role)
holds the MQTT passwords and the MQTT and TLS key passwords. On the host the data folder is owner-only (POSIX
`0700`, files `0600`; Windows: owner, SYSTEM and Administrators), so what needs care are
the copies: a copied data folder or Docker volume, a disk or VM image, a downloaded backup,
an export. Keep them like a password vault. If one leaked:
- change the third-party credentials where they are issued — the LDAP service account's
  password, the OIDC client secret, the SMTP password, the Microsoft 365 app's client secret, the webhook URL (a new one from the
  chat service), the MQTT broker accounts, the archive destinations' accounts and keys, the PDU's
  webhook URLs and tokens and the boards' Linux passwords — and
  enter the new ones in ser2netweb;
- on each remote node of *Fleet updates*, revoke the token this node used there (Settings →
  *REST API token* → *More tokens*), then remove the node here and add it again with a new one;
- set a new cluster key on every node (Settings → LAN cluster → *Generate a new key and
  save*, with "keep accepting the current one for 7 days" unticked);
- Settings → Web UI access → *Sign out everyone*: a new session key, so a sign-in made
  with the old one stops working;
- change the passwords of local accounts that could be guessed (their hashes are in the
  copy), and set up two-factor sign-in again (a new key) for the accounts that use it;
- replace a TLS certificate whose key file was in the copy too (`tls/`, a key next to the
  data): its key password, if any, is in `config.json`.

### Browser protections
The web UI sends a Content-Security-Policy that allows scripts only from its own files
(no inline scripts or event handlers, no `eval`), no `<base>`, no plugins, no framing, and
forms that post only to the UI itself. Inline *styles* are allowed (`style-src
'unsafe-inline'`): the console's xterm.js renderer adds `<style>` elements and style
attributes at runtime and has no nonce support (upstream issue xtermjs/xterm.js#4445);
this goes back to a strict `style-src` once a vendored xterm.js no longer needs it. htmx
runs with `eval`, `<script>` elements in fragments and its injected indicator styles off.
Every response but the static files is sent with `Cache-Control: no-store`, so pages that
show a secret (a new API token or cluster key, the mapping form, a backup or the export)
are kept neither in the browser's cache nor for its Back button. A change the browser
says a page of another site sent (`Sec-Fetch-Site`, `Origin`; another port of the same host
counts) is refused before its CSRF token is looked at, and the token is renewed at every
sign-in and sign-out. With admin TLS, responses carry `Strict-Transport-Security` for one
year by default; since it covers every port of the host name, Settings → Admin TLS →
*HSTS max-age* changes how long (0 sends `max-age=0`, which makes browsers forget it).
Behind a TLS reverse proxy the cookies are Secure too (`X-Forwarded-Proto: https`), HSTS
goes through it only when Settings → Reverse proxy asks for it, and `X-Forwarded-For` is
believed only from the proxies listed there (none by default), so a client can't choose
the address the sign-in limits and the audit log see ([docs/REVERSE-PROXY.md](docs/REVERSE-PROXY.md)).

## Türkçe

### Desteklenen sürümler
Güvenlik düzeltmeleri **son sürüme** gelir
([Releases](https://github.com/haliskilic/ser2netweb/releases) sayfasındaki en yeni
`vX.Y.Z`). Bildirmeden önce lütfen güncelleyin; 2.x'in herhangi bir sürümünden
yükseltmede `config.json` olduğu gibi kalır.

### Güvenlik açığı bildirme
**Lütfen herkese açık issue açmayın.** Özel olarak bildirin:
- GitHub: **Security → Report a vulnerability** (özel bildirim):
  <https://github.com/haliskilic/ser2netweb/security/advisories/new>
- e-posta: **mail@haliskilic.com.tr**

Sürümü (`ser2netweb --about`), kurulum şeklini (binary, .deb / .rpm paketi, Docker,
pip / pipx, Homebrew, AUR, snap, kaynak), tekrarlama adımlarını ve gördüğünüz etkiyi yazın. Size dönüş yapılır
ve yayımlama tarihi sizinle birlikte belirlenir; herkese açıklamadan önce düzeltme için
süre tanıyın. İstemediğiniz sürece adınız sürüm notlarında anılır.

### Kapsam
Kapsamda: web arayüzü ve girişi (yerel hesaplar, LDAP, OIDC), roller, CSRF ve oturum
yönetimi, REST API ve token'ı, konsol WebSocket'i, LAN cluster uç noktaları ve anahtarı,
veri köprüleri (erişim listeleri, TLS), Modbus eşlemelerinin MQTT / Sparkplug komutları,
config/yedek/trace dosyaları, standalone binary'ler, Docker imajı ve sürüm hattı.
ser2netweb'in kişiler hakkında neyi sakladığı ve gönderdiği, ne kadar tuttuğu ve nasıl
silineceği: [docs/tr/PRIVACY.md](docs/tr/PRIVACY.md).

Tek başına açık sayılmayanlar: bir admin'in bilerek seçtiği ayarlar (ör. güvenilir ağda
girişin kapatılması, düz HTTP, `0.0.0.0`'a bağlama) ya da saldırganın makineyi veya admin
hesabını zaten ele geçirmiş olmasını gerektiren bulgular.

### Sağlamlaştırma
Rehberin [**Güvenlik**](docs/tr/kilavuz/security.md) bölümüne bakın: arayüzü `127.0.0.1`'e
bağlayın ya da TLS açın,
girişi zorunlu tutun, herkese gereken en düşük rolü verin, veri portlarında erişim
listesi kullanın, cluster anahtarını gizli tutun ve yazılabilir Modbus noktalarının MQTT
komut topic'lerine yalnızca güvendiğiniz istemcilerin yayın yapmasına izin verin (broker
ACL'leri; broker bağlantısı için TLS ve kimlik bilgisi): ser2netweb MQTT komutlarının
kimliğini kendisi doğrulamaz. UDP eşlemelerinde erişim listesi taklit edilebilen bir kaynak
adresine bakar: bir yanıt adresi girin, güvenilmeyen ağlarda TLS'li TCP'yi ya da bir
güvenlik duvarını tercih edin.

### Saklanan gizli değerler
`config.json`, ser2netweb'in kendisinin kullanması gereken gizli değerleri açık metin tutar:
LDAP bind parolası, OIDC client secret, SMTP parolası, Microsoft 365 uygulamasının client
secret'ı, webhook URL'si, her eşlemenin MQTT
broker parolası ve MQTT istemci anahtarı parolası, CAN hatlarınınkiler, TLS anahtar parolaları (bir eşlemenin,
yönetim arayüzünün), cluster anahtarı (planlı bir anahtar değişikliği sırasında öncekiyle
birlikte), oturumları imzalayan oturum anahtarı (`secret_key`), iki adımlı giriş
kullanan her hesabın anahtarı, trafik geçmişinin arşiv hedeflerinin kimlik bilgileri
(parolalar, SSH özel anahtarları ve onların parolaları, S3 gizli anahtarları:
`history.archive`), önyükleyici ayarlarının gizli değerleri — bir kartın otomatik açılışı
durduran metni, Linux oturum açma parolası, sıfırlama webhook'unun URL'leri ve başlık satırı
(`bootenv.boards.<id>.credentials`; 3.7'deki bir profilin kendi değerleri,
`bootenv.profiles.<name>.credentials`, orada kullanılmadan kalır; henüz yanıtlanmamış bir
güç açma isteği webhook'ununkileri `bootenv/power-on.json`'da tutar) — ve bu düğümün *Filo
güncellemeleri*'nin uzak düğümlerinde kullandığı REST API token'ları (`fleet.nodes[].token`).
Yedek parolasının ise yalnızca verdiği açık anahtar saklanır: hedeflere giden şifreli
yapılandırma yedeklerinin şifresini düğümdeki hiçbir şey çözemez. Parolanın verdiği doğrulama
anahtarı da orada durur (`history.archive.backup_secret.auth`): her yedeği mühürler, böylece
bir hedefi okuyabilen biri sahte yedek üretemez; şifreyi yalnızca parola çözer. Yerel parolalar
scrypt hash'i olarak, bu düğümün kendi REST API token'ları yalnızca hash'leri olarak saklanır. `backups/` dosyanın önceki
kopyalarını tutar (indirilen bir yedekte oturum anahtarı yoktur), eşleme dışa aktarımı
(operator rolü) da MQTT ve TLS anahtar parolalarını içerir. Makinede veri klasörü yalnızca
sahibine açıktır (POSIX `0700`, dosyalar `0600`; Windows: sahip, SYSTEM ve Administrators),
bu yüzden dikkat isteyen kopyalardır: kopyalanan bir veri klasörü ya da Docker volume'u,
bir disk ya da VM imajı, indirilen bir yedek, bir dışa aktarım. Bunları bir parola kasası
gibi koruyun. Biri sızarsa:
- üçüncü taraf kimlik bilgilerini verildikleri yerde değiştirin — LDAP servis hesabının
  parolası, OIDC client secret, SMTP parolası, Microsoft 365 uygulamasının client secret'ı,
  webhook URL'si (sohbet servisinden yenisi),
  MQTT broker hesapları, arşiv hedeflerinin hesapları ve anahtarları, PDU'nun webhook
  URL'leri ve token'ları, kartların Linux parolaları — ve yenilerini ser2netweb'e girin;
- *Filo güncellemeleri*'nin her uzak düğümünde bu düğümün orada kullandığı token'ı iptal edin
  (Ayarlar → *REST API token'ı* → *Diğer token'lar*), sonra düğümü burada kaldırıp yeni bir
  token'la yeniden ekleyin;
- her düğümde yeni bir cluster anahtarı ayarlayın (Ayarlar → LAN cluster → *Yeni anahtar
  üret ve kaydet*; "mevcut anahtarı 7 gün daha kabul et" kutusu işaretsiz);
- Ayarlar → Web arayüzü erişimi → *Herkesin oturumunu kapat*: yeni bir oturum anahtarı
  üretir, eskisiyle açılmış oturumlar çalışmaz olur;
- tahmin edilebilecek yerel hesap parolalarını değiştirin (hash'leri kopyada), iki adımlı
  giriş kullanan hesaplarda onu yeniden kurun (yeni bir anahtarla);
- anahtar dosyası da kopyada olan bir TLS sertifikasını yenileyin (`tls/`, verinin yanındaki
  bir anahtar): varsa anahtar parolası `config.json`'dadır.

### Tarayıcı tarafı korumalar
Web arayüzü, betiklere yalnızca kendi dosyalarından izin veren bir Content-Security-Policy
gönderir (satır içi betik ya da olay işleyici yok, `eval` yok); `<base>`, eklenti ve
çerçeveleme yasaktır, formlar yalnızca arayüzün kendisine gönderilebilir. Satır içi
*stillere* izin verilir (`style-src 'unsafe-inline'`): konsoldaki xterm.js çizicisi
çalışırken `<style>` öğeleri ve style öznitelikleri ekliyor ve nonce desteği yok (upstream
sorunu xtermjs/xterm.js#4445); gömülü xterm.js buna ihtiyaç duymadığında katı `style-src`'ye
dönülecek. htmx'te `eval`, parçalardaki `<script>` öğeleri ve kendi eklediği gösterge
stilleri kapalıdır. Statik dosyalar dışındaki her yanıt `Cache-Control: no-store` ile
gönderilir; böylece gizli bir değer gösteren sayfalar (yeni API token'ı ya da cluster
anahtarı, eşleme formu, bir yedek ya da dışa aktarma) ne tarayıcının önbelleğinde ne de
Geri tuşu için saklanır. Tarayıcının başka bir sitenin sayfasından geldiğini söylediği bir
değişiklik (`Sec-Fetch-Site`, `Origin`; aynı host'un başka bir portu da sayılır) CSRF
token'ına bakılmadan reddedilir; token her giriş ve çıkışta yenilenir. Admin TLS açıkken
yanıtlar varsayılan olarak bir yıllık `Strict-Transport-Security` taşır; host adının tüm
portlarını kapsadığı için süresi Ayarlar → Admin TLS → *HSTS max-age* ile değiştirilebilir
(0, tarayıcıların bunu unutmasını sağlayan `max-age=0` gönderir). TLS sonlandıran bir
reverse proxy arkasında da cookie'ler Secure olur (`X-Forwarded-Proto: https`), HSTS proxy
üzerinden yalnızca Ayarlar → Reverse proxy isterse gönderilir ve `X-Forwarded-For` yalnızca
orada listelenen proxy'lerden gelince dikkate alınır (varsayılan olarak hiçbiri); böylece bir
istemci giriş sınırlarının ve denetim kaydının gördüğü adresi seçemez
([docs/tr/REVERSE-PROXY.md](docs/tr/REVERSE-PROXY.md)).
