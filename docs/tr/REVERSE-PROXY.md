**🌐 [Türkçe](REVERSE-PROXY.md) · [English](../REVERSE-PROXY.md)**

# ser2netweb'i bir reverse proxy arkasında çalıştırmak

Web arayüzünün önündeki bir reverse proxy (nginx, Apache, Caddy, Traefik, IIS), arayüze
tarayıcılarınızın zaten güvendiği bir sertifikayla HTTPS vermenin ya da birkaç servise tek bir
ad vermenin olağan yoludur. ser2netweb'in kendisi o zaman yalnızca proxy ile, düz HTTP konuşur.
Bu sayfa web arayüzünün proxy'den ne beklediğini, bunun için **Ayarlar → Reverse proxy**'deki
ayarları, örnekleri ve bir şey çalışmadığında nelere bakılacağını anlatır. (Örnekler,
`tests/web/test_reverse_proxy.py`'nin taklit bir proxy ile denetlediklerine dayanır. Aşağıdaki
iki nginx bloğu CI'da olduğu gibi çalıştırılır: `tests/nginx_proxy.py` onları `docs/REVERSE-PROXY.md`'den alır, ser2netweb'i
arkalarına koyar ve web arayüzünü, girişi, konsolu ve hex görünümünü, REST API'yi ve
istemcinin adresini, Güvenilen proxy'ler ayarlıyken ve değilken, `/`'de ve yolun altında denetler.)

Proxy'den yalnızca web arayüzü geçer. Eşleme portları (raw TCP, telnet, RFC 2217,
Modbus TCP) HTTP değildir: istemciler onlara doğrudan bağlanmaya devam eder. LAN cluster
düğümleri de birbirinin arayüz portunu doğrudan çağırır (sonraki bölüm).

## Kontrol listesi

1. **Tarayıcının adresini iletin**, 80/443 değilse port dahil: `Host` olarak
   (nginx `proxy_set_header Host $http_host;`, Apache `ProxyPreserveHost On`) ya da
   `X-Forwarded-Host` olarak. Web arayüzü, başka bir sitenin sayfasının gönderdiği formları ve
   konsol ile hex görünümü WebSocket'lerini reddeder; kendi sayfalarını bu adresten (ya da
   aşağıdaki genel URL'den) tanır.
2. **WebSocket yükseltmelerini geçirin** (konsol ve hex görünümü).
3. **`X-Forwarded-For` ve `X-Forwarded-Proto` gönderin** ve proxy'yi **Güvenilen proxy'ler**
   altında listeleyin. Ancak o zaman giriş sınırları, denetim kaydı ve all.log her istemcinin
   kendi adresini görür; yoksa her kullanıcı proxy'nin adresine sahip olur ve herhangi birinden
   5 dakikada 8 yanlış parola, giriş sayfasının herkese HTTP 429 vermesine yol açar.
4. **Genel URL'yi ayarlayın** (`https://ser2netweb.example.com`): kullanıcıların açtığı adres.
5. **Arayüz portunu ağdan uzak tutun**: onu `127.0.0.1`'e bağlayın (proxy aynı makinedeyken,
   yerel bir kurulumda), Docker'da yalnızca host'a yayımlayın
   (`127.0.0.1:8080:8080`), ya da proxy aynı Docker ağında çalışıyorsa hiç yayımlamayın.
6. **Host adı başına `/`'de tek kurulum**, ya da her biri kendi yolunun altında: yolu
   kurulumun genel URL'sinde verin (`https://gw.example.com/line1`).
7. **Tek oturum açma:** kimlik sağlayıcıya `<genel URL>/auth/oidc/callback` adresini kaydedin
   (Ayarlar → Tek oturum açma (OIDC) tam değeri gösterir) ya da orada *Redirect URI*'yi ayarlayın.
8. **LAN cluster:** düğümler birbirini doğrudan `admin_ui.port` üzerinden çağırır (Bildirilen IP
   ya da elle eklenen eşlerin adresi), asla proxy üzerinden değil; filo görünümünün *Aç* bağlantısı
   da bu doğrudan adrestir. Bir proxy arkasında `127.0.0.1`'e bağlı bir düğüme
   eşleri ulaşamaz: onu LAN adresine bağlayın ve proxy ile diğer düğümler dışındaki herkesi bir
   güvenlik duvarıyla porttan uzak tutun.

## Ayarlar → Reverse proxy

| Ayar | `config.json` | Yalnızca bir çalıştırma için | Varsayılan |
|---|---|---|---|
| Genel URL | `admin_ui.public_url` | `SER2NETWEB_PUBLIC_URL` | yok |
| Güvenilen proxy'ler | `admin_ui.trusted_proxies` | `SER2NETWEB_TRUSTED_PROXIES` | yok |
| Proxy üzerinden gelen HTTPS isteklerinde HSTS gönder | `admin_ui.proxy_hsts` | — | kapalı |

Değişiklikler hemen geçerli olur. Bir ortam değişkeni bir değeri ayarlarken sayfa onu salt okunur
gösterir; değişken kaldırılınca kayıtlı değer yeniden geçerli olur (değişkenin değeri
`config.json`'a yazılmaz). Hiçbir şey ayarlı değilken 2.8'e göre üç şey farklıdır (bkz.
[2.8'den yükseltme](#28den-yükseltme)): X-Forwarded-For ve X-Forwarded-Proto artık hiç kimseden
dikkate alınmaz, cookie'lerin adları başkadır ve başka bir sitenin sayfasının gönderdiği bir form
ya da WebSocket reddedilir (`Origin` ya da `Sec-Fetch-Site`).

**Genel URL** — `http://` ya da `https://`, bir host adı ya da IP adresi, isteğe bağlı olarak
bir port ve bir yol; kullanıcı adı, sorgu ya da parça olmaz, bir yol da arayüzün kendi
sayfalarından biri gibi başlayamaz (`/api`, `/settings`, `/static`, 3.14.0'dan beri `/assistants`, …). Şuralarda kullanılır:

- bu arayüzün kendi sayfalarının bir adresi olarak: o adresteki bir sayfanın gönderdiği bir form
  ya da konsol, proxy hangi `Host`'u iletirse iletsin kabul edilir;
- *Redirect URI* boş bırakıldığında SSO redirect URI'si için: `<genel URL>/auth/oidc/callback`
  (genel URL olmadan eskisi gibi istekten oluşturulur; birini ayarlamak onu değiştirir, bu
  yüzden yeni değeri kaydedin);
- bildirimlerde: e-postalar ile Slack, Teams, Discord ve Telegram mesajları onunla biter,
  genel webhook JSON'u da bir `"url"` alanı alır;
- açılış log'unda (`admin UI on http://0.0.0.0:8080, published as https://…`) ve
  Ayarlar → Yönetim arayüzü altında.

Tek başına cookie'leri Secure yapmaz: arayüzü doğrudan `http://adres:port` ile açan biri
(filo görünümünün *Aç* bağlantısı bunu yapar) çalışmaya devam eder.

**Genel URL'deki bir yol** (`https://gw.example.com/ser2netweb`) arayüzü o yolun altında da
sunar: o yolun altında istenen bir sayfanın her bağlantısı, formu, yönlendirmesi ve WebSocket
adresi onunla başlar, REST API'nin OpenAPI `servers` girdisi de. Yolsuz bir istek eskisi gibi
tam olarak `/`'de sunulur; böylece LAN, cluster eşleri ve sağlık denetimi
etkilenmez. Proxy yolu olduğu gibi iletebilir (nginx `location /ser2netweb/ { proxy_pass
http://127.0.0.1:8080; }`, Caddy `handle`) ya da onu çıkarıp tam olarak o yolu
`X-Forwarded-Prefix` olarak gönderebilir (Traefik'in `StripPrefix`'i). Bir yolun altında
arayüzün cookie'lerinin kendine özgü adları ve `Path=<path>` vardır; böylece aynı sitenin
`/`'deki başka bir kurulumu kendi cookie'lerini karıştırmaz; kullanıcılar orada bir kez daha
giriş yapar. (Cookie adları, 8080 değilse adresteki portu ve HTTPS'i de izler: bkz.
*Secure cookie'ler*.)

**Güvenilen proxy'ler** — boşluk ya da virgülle ayrılmış IP adresleri ya da ağlar (CIDR):
`127.0.0.1`, `172.18.0.0/16`, `2001:db8::/64`. `X-Forwarded-For` (istemcinin adresi) ve
`X-Forwarded-Proto` (tarayıcının HTTPS kullanıp kullanmadığı) yalnızca bunlardan birinden gelen
bir bağlantıda dikkate alınır. İstemci, `X-Forwarded-For`'daki güvenilen proxy olmayan son
girdidir (her proxy kendisine ulaşılan adresi sona ekler); böylece bir istemcinin kendi
`X-Forwarded-For`'u sayılmaz; IP adresi olmayan bir girdi hiçbir zaman alınmaz. İstemcileriniz
arayüzün portuna doğrudan ulaşabildiği sürece onların bulunduğu ağlara (`0.0.0.0/0`, LAN)
güvenmeyin: oradaki herkes o zaman giriş sınırlarının gördüğü adresi seçebilir.

`FORWARDED_ALLOW_IPS`, uvicorn'un 2.8.1'e kadar çalışan değişkeni, ne ayar ne de
`SER2NETWEB_TRUSTED_PROXIES` bir liste vermediğinde hâlâ okunur (açılış log'u bunu söyler);
oradaki `*` için uyarılır.

Arayüzün dinleyicisinin bağlantı sınırları (`admin_ui.max_connections_per_ip`) bağlantıların
kendisini sayar; bu yüzden hâlâ proxy'nin adresini görür: birçok kullanıcı tek bir proxy'yi
paylaşıyorsa adres başına sınırı yükseltin.

**Proxy üzerinden gelen HTTPS isteklerinde HSTS gönder** — HTTPS üzerinden gelen isteklerin
(`X-Forwarded-Proto: https`) yanıtlarında, Ayarlar → Yönetim arayüzü için TLS (HTTPS) altında
ayarlanan max-age ile `Strict-Transport-Security`. Tarayıcılar o zaman o host adı için, her
portta, o süre boyunca yalnızca `https://` kullanır: doğrudan bir `http://ad:8080` onlarda artık
açılmaz. Varsayılan olarak kapalı; bunun yerine başlığı proxy kendisi gönderebilir (aşağıdaki
örnekler).

**Secure cookie'ler** ayar gerektirmez: oturum, CSRF, dil, SSO ve iki adımlı giriş
(`ser2net_2fa`, parola ile kod arasında) cookie'leri, tarayıcı HTTPS kullandığında Secure
olur: yönetim arayüzü TLS'i ile ya da isteğin ilk
`X-Forwarded-Proto`'su (ya da `Forwarded: proto=`) `https` olduğunda, hangi istemciden gelirse
gelsin — bu başlık cookie'leri yalnızca daha sıkı yapabilir. Bu yüzden nginx'in
`proxy_cookie_flags`'ı gerekmez (Ubuntu 22.04'teki gibi 1.19.3'ten eski nginx'te yoktur).
HTTPS üzerinden cookie'lerin adı `__Host-…` olur (bir yolun altında `__Secure-…`; kendi yolu
olan SSO ve iki adımlı giriş cookie'leri her zaman `__Secure-…`) ve 8080 dışındaki bir portta
adları portun bir etiketini taşır; böylece `https://ser2netweb.example.com`'un Secure
cookie'leri hiçbir zaman `http://ser2netweb.example.com:8080`'in yoluna çıkmaz. Adlar arayüzün
gördüğü `Host`'u (portu) ve şemayı izler; bu da tarayıcının adresini değiştirmeden iletmek için
bir neden daha.

## Örnekler

Her biri: `ser2netweb.example.com` için TLS proxy'de, ser2netweb aynı makinede
`127.0.0.1:8080`'de (Güvenilen proxy'ler: `127.0.0.1`), Genel URL `https://ser2netweb.example.com`.

**nginx** (`$http_host` tarayıcının gönderdiğidir, port dahil; nginx'in varsayılanı
`Host $proxy_host` ise upstream'in adresidir):

```nginx
map $http_upgrade $connection_upgrade { default upgrade; '' close; }   # in http { }

server {
    listen 443 ssl;
    server_name ser2netweb.example.com;
    # ssl_certificate / ssl_certificate_key …
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        # HSTS from the proxy instead of ser2netweb (optional):
        # add_header Strict-Transport-Security "max-age=31536000" always;
    }
}
```

Bir yolun altında (Genel URL `https://gw.example.com/ser2netweb`), `http { }` içinde aynı
`map` ile: `proxy_pass` adresten sonra yol olmadan yazılır, böylece nginx `/ser2netweb/…`'yi
olduğu gibi iletir:

```nginx
server {
    listen 443 ssl;
    server_name gw.example.com;
    # ssl_certificate / ssl_certificate_key …
    location /ser2netweb/ {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
    }
}
```

**Apache** 2.4.47 ya da sonrası (`mod_proxy_http` ve `mod_headers`; eski sürümler WebSocket'ler
için `mod_proxy_wstunnel` ister). `mod_proxy` `X-Forwarded-For`'u kendisi gönderir:

```apache
<VirtualHost *:443>
    ServerName ser2netweb.example.com
    # SSLEngine on, SSLCertificateFile / SSLCertificateKeyFile …
    ProxyPreserveHost On
    RequestHeader set X-Forwarded-Proto "https"
    ProxyPass        / http://127.0.0.1:8080/ upgrade=websocket
    ProxyPassReverse / http://127.0.0.1:8080/
</VirtualHost>
```

Bir yolun altında: `ProxyPass /ser2netweb/ http://127.0.0.1:8080/ser2netweb/ upgrade=websocket` (ve
aynı `ProxyPassReverse`).

**Caddy** varsayılan olarak `Host`'u korur, WebSocket'leri geçirir ve `X-Forwarded-For` / `-Proto` gönderir:

```caddyfile
ser2netweb.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Bir yolun altında: `handle /ser2netweb* { reverse_proxy 127.0.0.1:8080 }` (`handle_path` değil,
`handle`: `handle_path` yolu haber vermeden çıkarır).

**Traefik** (Docker etiketleri; Traefik `Host`'u korur, WebSocket'leri geçirir ve
`X-Forwarded-*` başlıklarını gönderir). ser2netweb'in onu gördüğü adrese güvenin: Docker ağının
alt ağına ya da Traefik container'ının sabit bir `ipv4_address`'ine:

```yaml
    labels:
      - traefik.enable=true
      - traefik.http.routers.ser2netweb.rule=Host(`ser2netweb.example.com`)
      - traefik.http.routers.ser2netweb.tls=true
      - traefik.http.services.ser2netweb.loadbalancer.server.port=8080
```

Bir yolun altında: ``rule=Host(`gw.example.com`) && PathPrefix(`/ser2netweb`)`` ve `/ser2netweb`
için bir `StripPrefix` middleware'i (`X-Forwarded-Prefix` gönderir).

**IIS**, Application Request Routing ve URL Rewrite ile: *WebSocket Protocol* özelliğini kurun
ve tarayıcının host adını koruyun (ARR'nin varsayılanı onu değiştirir):

```bat
%windir%\system32\inetsrv\appcmd.exe set config -section:system.webServer/proxy -preserveHostHeader:true /commit:apphost
```

ve rewrite kuralının (`http://127.0.0.1:8080/{R:1}`'e) `HTTP_X_FORWARDED_PROTO` sunucu
değişkenini `https` yapmasını sağlayın (onu sitenin izin verilen sunucu değişkenlerine ekleyin).
ARR, *Preserve client IP* açıkken (varsayılanı) `X-Forwarded-For` gönderir. Windows servisi
için Güvenilen proxy'leri ortam değişkenleriyle değil, Ayarlar'dan ayarlayın.

**Docker Compose**, önde Caddy ve yayımlanmamış arayüz portuyla:

```yaml
services:
  ser2netweb:
    image: ghcr.io/haliskilic/ser2netweb:latest
    environment:
      SER2NETWEB_PUBLIC_URL: https://ser2netweb.example.com
      SER2NETWEB_TRUSTED_PROXIES: 172.30.0.0/24       # aşağıdaki ağ
    ports: ["4001:4001"]                           # yalnızca eşlemeler; 8080 yok
    networks: [web]
    # devices:, volumes: docker-compose.yml'deki gibi
  caddy:
    image: caddy:2
    command: caddy reverse-proxy --from ser2netweb.example.com --to ser2netweb:8080
    ports: ["80:80", "443:443"]
    networks: [web]
networks:
  web:
    ipam:
      config: [{subnet: 172.30.0.0/24}]
```

## Bir şey çalışmadığında

all.log web arayüzünün neyi neden reddettiğini yazar:

- `refused POST /settings/… from …: sent by a page of another site (Origin '…'; this UI was
  addressed as '…')` — bir form 403 ile başarısız olduysa ya da `refused WebSocket …` görünüp
  konsol *konsol bağlantısı kesildi* gösteriyorsa: proxy tarayıcının adresini iletmiyor
  (kontrol listesinin 1. maddesi) ya da Genel URL kullanıcıların açtığı adres değil.
- `X-Forwarded-For from 172.18.0.5 is ignored: 172.18.0.5 is not a trusted proxy …` (saatte
  bir) — o adresi Güvenilen proxy'ler altında listeleyin. O zamana kadar denetim kaydı her
  kullanıcı için onu gösterir ve herhangi birinden gelen çok sayıda yanlış parola herkese 429 verdirir.
- Giriş sayfası giriş yapmadan yeniden yükleniyor: proxy, tarayıcının `http://` üzerinden açtığı
  bir sayfa için `X-Forwarded-Proto: https` gönderiyor (cookie'ler o zaman Secure olur, tarayıcılar
  da onları `http://` üzerinden reddeder) ya da bir istekten ötekine farklı bir `Host` gönderiyor.
- SSO sağlayıcısı redirect URI'nin kayıtlı olmadığını söylüyor: onu Ayarlar → Tek oturum açma
  (OIDC)'deki değerle ve all.log'daki `OIDC login init … redirect URI …` satırıyla karşılaştırın.

## 2.8'den yükseltme

2.8.1'e kadar web arayüzü (uvicorn), `127.0.0.1` ya da `::1`'den gelen her bağlantıdan
`X-Forwarded-For` ve `X-Forwarded-Proto`'yu, değeri ne olursa olsun dikkate alıyordu. 2.9'dan
itibaren onları yalnızca güvenilen proxy'lerden dikkate alır. Bu yüzden `X-Forwarded-For`
gönderen, aynı makinedeki bir proxy, `127.0.0.1` Güvenilen proxy'ler altında listelenene kadar
her kullanıcı için `127.0.0.1` gösterir (denetim kaydı, adres başına giriş sınırı); all.log
bunu saatte bir söyler. Ayarladığınız bir `FORWARDED_ALLOW_IPS` çalışmaya devam eder. Bir TLS
proxy arkasındaki Secure cookie'ler sizden bir şey gerektirmez; adları `__Host-…` olur (8080
dışındaki bir portta da o portun bir etiketini taşır) ve 2.8'den kalan bir giriş bir sonraki
sayfasında yeni ada taşınır; böylece kimsenin yeniden giriş yapması gerekmez.

**`Host`'u değiştiren düz HTTP bir proxy** (nginx'in varsayılanı `proxy_set_header Host
$proxy_host`, `Host $http_host` olmadan bir `proxy_pass http://127.0.0.1:8080`) 2.8 ile
çalışıyordu; 2.9'dan itibaren arayüzün onun üzerinden açılan her formu ve konsolu 403 alır,
çünkü tarayıcının gönderdiği `Origin` arayüzün gördüğü adres değildir. `Host $http_host` (ya da
`X-Forwarded-Host`) iletin ya da genel URL'yi ayarlayın. HTTPS üzerinden tarayıcının
`Sec-Fetch-Site: same-origin`'i tek başına bir formu geçirir; bu yüzden bir TLS proxy
genellikle çalışmaya devam eder; all.log reddedilen her `Origin`'i arayüzün gördüğü adresle
birlikte yazar.
