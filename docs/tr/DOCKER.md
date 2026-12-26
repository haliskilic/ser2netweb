**🌐 [Türkçe](DOCKER.md) · [English](../DOCKER.md)**

# ser2netweb'i Docker'da çalıştırma

ser2netweb her sürümle birlikte resmi bir `Dockerfile`, örnek bir `docker-compose.yml` ve
amd64, arm64 ve arm/v7 (32-bit ARM: 32-bit Raspberry Pi OS, armv7 gateway'ler; 2.9.0'dan
beri) için yayımlanmış bir imaj sunar: `ghcr.io/haliskilic/ser2netweb` (`:latest` ya da bir
sürüm etiketi). 2.9.x'e kadar imaj `ghcr.io/haliskilic/ser2net` idi: o imaj artık yok
(2026-11-13'ten beri onu çekmek başarısız olur), bu yüzden imajı `ghcr.io/haliskilic/ser2netweb`
olarak değiştirin (aşağıda *2.9.x'ten yükseltme*). Aynı imaj Docker Hub'da da var:
`docker.io/haliskilic/ser2netweb` (aşağıda *Docker Hub*).
Yayımlanan imaj, sürümün her mimaride smoke test ettiği derlemenin ta kendisidir (aynı
digest; arm/v7 emülasyonla, çünkü hiçbir runner'da o işlemci yok); `:X.Y.Z`, `:X.Y` ve
`:latest` etiketleri ancak bundan sonra eklenir. arm/v7'de imaj psutil ve cffi'yi hash
kilitli kaynak sürümlerinden derler (PyPI'da o işlemci için wheel'leri yok); geri kalan her
şey ve amd64 ile arm64'teki her paket hash kilitli wheel'dir. Bir ön sürüm (`X.Y.Z-rc.N`) yalnızca kendi etiketini alır, hiçbir zaman `:X.Y` ya da `:latest`'i almaz.

**Sürümler arasında** imaj güncel tutulur. Her pazartesi
`.github/workflows/image-refresh.yml`, `:latest`'i bilinen güvenlik açıklarına karşı tarar
(düzeltmesi olan HIGH ve CRITICAL açıklar deponun code scanning'ine gider) ve temel imajın
(`python:3.12-slim-trixie`: Debian 13 üzerinde CPython 3.12) `:latest` derlendiğinden beri
değişip değişmediğine bakar. Değiştiyse en son sürümü etiketinden yeni taban üzerinde yeniden
derler — aynı ser2netweb kodu ve aynı hash kilitli Python paketleriyle —, `:latest`'in
bulunduğu her platformda smoke test eder (amd64 ve arm64 doğrudan, arm/v7 QEMU altında) ve `:X.Y` ile `:latest`'i ona taşır. `:X.Y.Z` her zaman
sürümünün yayımladığı imaj olarak kalır. Bir yenileme sürerken yayımlanan sürümün etiketleri
yerinde kalır (yenileme o zaman hiçbirini taşımaz); en son sürüm olmayan bir `:latest` de aynı
şekilde yeniden derlenir. Böylece `:latest` / `:X.Y` Debian, OpenSSL ve
CPython 3.12.x düzeltmelerini bir hafta içinde alır; bir otomatik güncelleyici (Watchtower ve
benzerleri) bu olduğunda container'ı yeniden başlatır. Yalnızca siz karar verdiğinizde
değişsin istiyorsanız `:X.Y.Z`'yi (ya da bir digest'i) kullanın. Taban bir Debian kod adı
etiketidir; bu yüzden bir yenileme hiçbir zaman yeni bir Debian ana sürümüne geçmez, bunu
yalnızca bir ser2netweb sürümü yapar.
Her imaj tabanını kaydeder:
`docker inspect -f '{{ index .Config.Labels "org.opencontainers.image.base.digest" }}' ghcr.io/haliskilic/ser2netweb:latest`.
Derleme kaynağı imzası (build provenance): `gh attestation verify oci://ghcr.io/haliskilic/ser2netweb:latest -R haliskilic/ser2netweb`
(bir sürümün imajının imzasını `release.yml`, yenilenmiş bir imajınkini `image-refresh.yml` oluşturur).

## Docker Hub

`docker pull haliskilic/ser2netweb:latest` (ya da `:X.Y`, `:X.Y.Z`) GHCR'daki imajı getirir:
bir sürüm test ettiği imajı GHCR'da etiketleyince (ve haftalık bir yenileme `:X.Y` ile
`:latest`'i orada taşıyınca) `.github/workflows/docker-hub.yml` o digest'i
`docker buildx imagetools create` ile aynı etiketlerle Docker Hub'a kopyalar. Hiçbir şey
yeniden derlenmez; bu yüzden digest iki registry'de de aynıdır, derleme kaynağı imzası da:
`gh attestation verify oci://docker.io/haliskilic/ser2netweb:latest -R haliskilic/ser2netweb`.
Hangi registry işinize geliyorsa onu kullanın (Docker Hub anonim pull'ları bir hız sınırına
sayar); `docker-compose.yml` GHCR'ı kullanır. Docker Hub'da yalnızca 3.0.0 ve sonrası var
(2.x imajları oraya hiç kopyalanmadı).

Bakımcı için: kopyalama, deponun `DOCKERHUB_USERNAME` (Docker Hub hesabı) ve
`DOCKERHUB_TOKEN` secret'larını gerektirir (hub.docker.com -> Account settings -> Personal
access tokens -> Generate new token, erişim *Read & Write*; bir Docker Hub organizasyonuyla
onun adı da `DOCKERHUB_NAMESPACE` depo değişkeni olarak). Bunlar yoksa kopyalama bir notla
atlanır. Actions -> *Docker Hub mirror* -> *Run workflow*, bir sürüm etiketiyle (ör.
`v3.0.0`) var olan bir sürümü kopyalar: onun `X.Y.Z`'sini, GHCR'dakiler hâlâ o imajı
gösterdiği sürece `X.Y` / `latest`'i de.

## 2.9.x'ten yükseltme

Proje 2.9.x'e kadar ser2net adını taşıyordu. Docker için bu, veriyi değil adları değiştirir:

- **İmaj** `ghcr.io/haliskilic/ser2netweb`'tir ve onu değiştirmeniz gerekir: eski imaj
  `ghcr.io/haliskilic/ser2net` artık yok. 2026-11-13'ten beri, etiketi ne olursa olsun,
  onu her çekme başarısız olur: çalışan bir container host'ta zaten bulunan imajla
  çalışmayı sürdürür, ama `docker compose pull`, bir otomatik güncelleyici (Watchtower ve
  benzerleri) ya da yeni bir host hiçbir şey alamaz. Compose dosyanıza ya da `docker run`
  komutunuza `image: ghcr.io/haliskilic/ser2netweb:latest` (ya da sabitlediğiniz etiketi)
  yazın; veri olduğu gibi kullanılır (sonraki madde). 2.x imajları eski adla birlikte gitti:
  registry'de yalnızca 3.0.0 ve sonrası var, bir 2.x imajı da ancak etiketinden derlenebilir
  (`git checkout v2.9.0 && docker build .`).
- **Veri** olduğu gibi kalır: `/data`, aynı uid/gid 10001 hesabı (artık `ser2net` yerine
  `ser2netweb` adında), aynı dosyalar. Taşınacak bir şey yok.
- **Ortam değişkenleri** `SER2NETWEB_*`'dir; `SER2NET_*` adları da çalışmaya devam eder
  (ikisi de ayarlıysa `SER2NETWEB_*` olan geçerlidir).
- **Bu deponun `docker-compose.yml`'i** artık servise ve container'a `ser2netweb` adını
  verir; volume'ü `ser2net-data` adını korur, yani aynı volume'dür. Yeni dosyayı aldığınızda
  onu bir kez şununla başlatın:
  ```bash
  docker compose up -d --remove-orphans
  ```
  Bu komut eski `ser2net` container'ını (portları o tutar) kaldırır ve `ser2netweb`'i aynı
  volume ile başlatır. Kendi compose dosyanızda imaj yolunu değiştirin (yukarıda); başka hiçbir şeyin değişmesi gerekmez.
  Container'ın adını veren komutlar (`docker exec ser2net …`) bundan sonra yeni adı alır.
- İmajın `HEALTHCHECK`'i `ser2netweb.py`'yi çalıştırır; `/app/ser2net.py`'yi çağıran bir
  override da hâlâ çalışır.

## Hızlı başlangıç (compose)

1. Seri port(lar)ınızı listelemek için `docker-compose.yml` → `devices:` kısmını düzenleyin.
   USB'yi çıkarıp takınca değişen numaralar eşlemeyi bozmasın diye kalıcı bir yolu tercih
   edin:
   ```yaml
   devices:
     - "/dev/serial/by-id/usb-FTDI_...-if00-port0:/dev/ttyUSB0"
   ```
   Bir by-id adı üretici, model ve seri numarasından oluşur: kendi seri numarası olmayan
   özdeş adaptörler (CH340, çoğu PL2303) aynı adı paylaşır ve udev onu yalnızca birine
   verir (hangisine verdiği bir yeniden başlatmada değişebilir). Bunları bunun yerine USB
   soketiyle verin (`/dev/serial/by-path/...:/dev/ttyUSB0`) ve her adaptörü kendi soketinde tutun.
2. `ports:` kısmını, oluşturacağınız her eşlemenin portunu yayınlayacak şekilde düzenleyin
   (yeni bir eşleme 4001 alır; [Portlar ve ağ](#portlar-ve-ağ)).
3. Başlatın:
   ```bash
   docker compose up -d
   ```
4. `http://<host>:8080` adresini açın ve ilk erişimde admin parolasını belirleyin — ya da ilk
   yöneticiyi tarayıcı olmadan oluşturun (sonraki bölüm). Container'ın içinde `<host>`
   makinenin kendi adı değildir; bu yüzden sayfa bir host adıyla (IP adresiyle değil)
   açıldığında kurulum sayfası tek kullanımlık bir kod ister, böylece başka web sayfaları yeni
   kurulumu ele geçiremez:
   `docker exec ser2netweb cat /data/setup-code.txt`.

## İlk yönetici ve hesap kurtarma

- **Başsız ilk yönetici:** parolayı container'a bir dosyada (Docker secret) verin ve
  `SER2NETWEB_ADMIN_PASSWORD_FILE`'ı o dosyaya yönlendirin; `SER2NETWEB_ADMIN_USER` adı
  belirler (varsayılan `admin`). Yalnızca henüz hiç hesap yokken kullanılır ve parola
  hiçbir zaman log'a yazılmaz:
  ```yaml
  services:
    ser2netweb:
      environment:
        SER2NETWEB_ADMIN_USER: "admin"
        SER2NETWEB_ADMIN_PASSWORD_FILE: /run/secrets/ser2netweb_admin
      secrets: [ser2netweb_admin]
  secrets:
    ser2netweb_admin:
      file: ./ser2netweb_admin.txt   # tek satır: parola (en az 8 karakter)
  ```
- **Parola unutuldu / hesap kilitlendi:** çalışan container'da yeni bir parola belirleyin —
  yeniden başlatma yok, başka hiçbir şey değişmez ve o hesabın her yerdeki oturumu kapanır
  (henüz olmayan bir ad yönetici olarak oluşturulur):
  ```bash
  docker exec -it ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --set-password admin
  ```
  Etkileşimsiz: `docker exec -i ser2netweb ... --set-password admin < password.txt`.
  `... --sign-out-all` web arayüzündeki her oturumu sonlandırır. `docker exec` root olarak
  çalışır; komut yazmadan önce `/data`'nın sahibine geçer, böylece dosya sahiplikleri doğru
  kalır.
- **Volume'deki `config.json` değişti:** `docker kill -s HUP ser2netweb` (ya da
  `docker exec ser2netweb python /app/ser2netweb.py --no-bootstrap --data-dir /data --reload` ya da
  Ayarlar → *Yapılandırma yedekleri* → *config.json'u yeniden yükle*) ser2netweb'in onu
  yeniden başlatmadan tekrar okumasını sağlar: ayarları değişmeyen eşlemeler istemcilerini
  korur, doğrulanmayan bir dosya hiçbir şeyi değiştirmez (nedenini log yazar). Yönetim
  arayüzünün adresi `SER2NETWEB_BIND_IP` / `SER2NETWEB_PORT`'tan gelir ve yeniden yükleme
  onu korur.

## Düz docker run

```bash
docker run -d --name ser2netweb --restart unless-stopped --init --stop-timeout 180 \
  -p 8080:8080 -p 4001:4001 \
  --device /dev/serial/by-id/usb-FTDI_...-if00-port0:/dev/ttyUSB0 \
  --log-opt max-size=10m --log-opt max-file=3 \
  -v ser2net-data:/data \
  ghcr.io/haliskilic/ser2netweb:latest
```

(Volume, 2.9.x komutunun verdiği `ser2net-data` adını korur: bir 2.9.x container'ını bu
komutla yeniden oluşturmak verisini bulur.)

- `--restart unless-stopped` container'ı bir çökmeden, Docker'ın yeniden başlamasından ya
  da bir elektrik kesintisinden sonra geri getirir. Bu seçenek olmadan başlatılan bir
  container biri elle başlatana kadar kapalı kalır; var olan bir container'a politikayı
  `docker update --restart unless-stopped ser2netweb` ile ekleyin.
- `--init` (compose: `init: true`) container'ın ilk süreci olarak küçük bir init çalıştırır;
  o da `docker stop`'u ser2netweb'e iletir. `--stop-timeout 180` (compose:
  `stop_grace_period: 180s`) Docker container'ı öldürmeden önce durdurmaya 180 sn'ye kadar
  süre tanır (elle verilen bir `docker stop` için: `docker stop -t 180`; Docker'ın
  varsayılanı 10 sn'dir ve ardından gönderilmemiş trace verisi ve son log satırları
  kaybolabilir). Durdurma genellikle saniyeler içinde biter; bir cihaz, bir MQTT broker'ı ya
  da bir istemci yanıt vermeyi bıraksa bile en fazla 25 sn sürer: süren bir yönetim arayüzü
  yanıtına 5 sn verilir, eşlemeler yan yana en fazla 15 sn'de durur, bir seri cihazın portu
  kapandıktan 2 sn sonra hâlâ almadığı çıktı atılır.
  Bunlara [önyükleyici ortamının](kilavuz/bootloader.md) iki beklemesi eklenir:
  saveenv'in yanıtını bekleyen bir iş önce o yanıtı alır (en fazla 30 sn: yazma ortasında
  portu kapatmak bir kartı bozuk bir ortamla bırakabilir), iki adımlı webhook
  sıfırlamalarının hâlâ yanıtlanmamış güç açma istekleri de en sonda beklenir (en fazla 2
  dakika; PDU başına yaklaşık 3 sn ve her biri için kuyruğun aralığı). Daha erken öldürülen
  bir container bu güç açma isteklerini diskte tutar ve bir sonraki açılışında önce onları
  gönderir.
- İmajı kendiniz derlemek için bir checkout'ta `docker build -t ser2netweb .` çalıştırın ve
  imaj adı olarak `ser2netweb` kullanın.

## Portlar ve ağ

- **Eşleme portları.** Container'ın dışından yalnızca yayınladığınız portlara ulaşılabilir
  ve her eşleme arayüzde verdiğiniz portta dinler (yeni bir eşleme 4001 alır). Her birini
  yayınlayın: `-p 4001:4001`, `-p 4002:4002`, bir UDP eşlemesi için `-p 4005:4005/udp`
  (compose: `ports:` altında); bunları değiştirmek container'ı yeniden oluşturmak demektir.
  Dışarı bağlanan (istemci) eşlemeler bir şey gerektirmez.
- **Host ağı** (`--network host`, compose'da `network_mode: host`, `-p` yok): her eşleme
  portuna oluşturulur oluşturulmaz ulaşılabilir ve LAN cluster'ın keşfi çalışır. İki şey
  değişir: `SER2NETWEB_BIND_IP` artık host'un kendi adreslerinden biridir (`0.0.0.0` =
  host'un tüm IPv4 arayüzleri, `*` = IPv4 ve IPv6, hepsi; arayüzü diğerlerinden uzak tutmak
  için LAN adresini ayarlayın),
  ve yetkisiz süreç orada 1024 altındaki portları açamaz (Modbus TCP'nin 502'si): 1024 ya da
  üstünü, bunlara izin verildiği varsayılan Docker ağını `-p 502:502` ile ya da
  `-e SER2NETWEB_LOW_PORTS=1`'i (compose: `environment:` altında) kullanın. Bu seçenek
  `CAP_NET_BIND_SERVICE` yetkisini sunucu için, yalnızca bu yetkiyi, korur; böylece eşleme
  düzenleyebilen herkes host'un 1024 altındaki boş her portunu açabilir. Container'da bu
  yetkinin bulunması gerekir (Docker'ın varsayılan kümesinde vardır);
  `--cap-drop NET_BIND_SERVICE` ile açılış yetkiyi tutamadığını söyler. Bunlar olmadan böyle
  bir porttaki eşleme panoda bir ipucuyla başarısız olur, 1024 altındaki bir yönetim arayüzü
  portu da açılıştaki bir uyarıda belirtilir.
- **LAN cluster.** Keşif (UDP broadcast, port 41750) Docker'ın varsayılan ağının dışına
  çıkmaz. Host ağını kullanın ya da Ayarlar → LAN cluster → Bildirilen IP'yi host'un LAN
  adresine ayarlayıp diğer düğümleri Manuel eşler altında listeleyin (her düğümde); arayüzü
  içeride ve dışarıda aynı portla yayınlayın (`8080:8080`), çünkü bir düğüm bu portu bildirir.
- **Bind adresi.** Yönetim arayüzü container'ın *içinde* `0.0.0.0`'a bağlanır
  (`SER2NETWEB_BIND_IP` ile, port için `SER2NETWEB_PORT` ile ayarlanır). Asıl sınır container
  ağı ve yayınlanan porttur — `8080`'i güvenilmeyen bir ağa TLS'siz yayınlamayın. Bu ortam
  değişkenleri her açılışta geçerli olur; böylece ayarların asıl kaynağı compose olarak kalır.
  Her biri tek başına çalışır: bind IP olmadan `SER2NETWEB_PORT` portu değiştirir ve bind
  IP'yi korur (3.0.0, bind IP'siz ayarlanan bir portu yok sayıyordu).
- **Değişken adları.** Her `SER2NETWEB_…` değişkeni 2.9.x'e kadarki adıyla, `SER2NET_…`
  olarak da okunur (`SER2NET_BIND_IP` vb.); böylece eski adları kullanan compose dosyaları
  ve `docker run` komutları çalışmayı sürdürür; ikisi de ayarlıysa `SER2NETWEB_…` olan
  geçerlidir. İmajın kendi varsayılanları (`SER2NET_BIND_IP=0.0.0.0`, `SER2NET_PORT=8080`)
  eski adları bilerek kullanır: sizin verdiğiniz değer, hangi adla olursa olsun, onların
  yerine geçer. Hepsi:
  [rehber, Ortam değişkenleri](kilavuz/command-line.md#ortam-değişkenleri).

## Reverse proxy arkasında

LAN'da ya da internette TLS için container'ın önünde bir reverse proxy olağan seçimdir (ya da
`admin_ui.tls_*`'ı ayarlayın). [REVERSE-PROXY.md](REVERSE-PROXY.md) nginx, Apache, Caddy,
Traefik ve IIS için ayarları ve örnekleri, önünde Caddy olan bir compose dosyasını da içerir.
Kısaca:

- proxy tarayıcının adresini `Host` (ya da `X-Forwarded-Host`) olarak iletir, WebSocket
  upgrade'lerini geçirir ve `X-Forwarded-For` / `X-Forwarded-Proto` gönderir;
- `SER2NETWEB_TRUSTED_PROXIES` proxy'nin adresini container'ın gördüğü şekliyle listeler
  (aynı ağdaki bir proxy container'ı: o ağın alt ağı; host'taki bir proxy: Docker'ın
  gateway'i, ör. `172.17.0.1`) ya da bunu Ayarlar → Reverse proxy yapar; all.log yok saydığı
  adresi yazar (`X-Forwarded-For from … is ignored`);
- `SER2NETWEB_PUBLIC_URL` kullanıcıların açtığı adrestir (`https://ser2netweb.example.com`
  ya da arayüz bir yolun altında sunuluyorsa o yolla: `https://gw.example.com/ser2netweb`);
- arayüz portu ağa açılmaz: onu yalnızca host'a yayınlayın (`127.0.0.1:8080:8080`), proxy
  aynı Docker ağında çalışıyorsa hiç yayınlamayın.

## Birden çok kurulum

Her kurulum için bir container; her birinin kendi volume'ü, `container_name`'i ve yayınlanan
arayüz portu olur (içeride hepsi 8080'de dinler: `-p 8081:8080`; LAN cluster için içeride ve
dışarıda aynı portu kullanın, `SER2NETWEB_PORT=8081` ve `-p 8081:8081`, çünkü bir düğüm bu
portu bildirir). Her birine `SER2NETWEB_NODE_NAME` ile (ya da Ayarlar → Yönetim arayüzü'nden)
bir ad verin: bildirimler, tarayıcı sekmesi, üst bar ve filo görünümü onları böylece ayırt
eder. Ad yoksa container'ın host adını gösterirler; `hostname:` / `--hostname` bir ad
vermedikçe bu, container'ın id'sidir ve her yeniden oluşturmada (bir imaj yükseltmesinde)
yeni bir id gelir. Tarayıcı oturumlarını ayrı tutar (8080'den başka bir portta çerezlerin
adları portun bir etiketini taşır). Başka bir kurulum yapmak için bir volume'ü kopyalamayın:
yeni kurulumu boş başlatın ve eşlemeleri içe aktarın (Ayarlar → Eşlemeleri dışa / içe
aktar); bir kopyanın cluster kimliği ve oturum anahtarı aynıdır. Rehberin
[*Aynı makinede birden çok kurulum*](kilavuz/service.md#aynı-makinede-birden-çok-kurulum) bölümünde
kontrol listesinin tamamı var.

## Seri cihazlar

- **Erişim.** Her portu `--device` ile verin (compose'da `devices:`). Bir cihaz container'ın
  içinde host'taki sayısal grubunu korur — Debian/Ubuntu'da 20, Fedora/RHEL'de 18 — ve
  entrypoint, seri bir adla bulduğu her cihazın grubunu sunucuya verir (`/dev/ttyUSB*`,
  `ttyACM*`, `ttyS*`, `ttyAMA*`, `ttymxc*`, … `/dev/rfcomm*`, `/dev/serial/by-id/*`,
  `/dev/serial/by-path/*`); bu yüzden `--group-add` gerekmez (bir konsolun `tty` grubu
  hiçbir zaman eklenmez). Container'ın içinde başka bir adla verilen bir cihaz
  (`--device /dev/ttyUSB0:/dev/plc`) yine de host'un cihazdan okunan sayısal seri GID'iyle
  `--group-add` gerektirir (`--group-add "$(stat -L -c %g /dev/ttyUSB0)"`: `-L`, kendi GID'i
  root'unki olan bir `/dev/serial/by-id` bağlantısını izler; seri grubu `uucp` olan Arch'ta
  `getent group dialout` bir şey bulmaz); 2.8.0 imajı da öyle. Sunucunun açamadığı bir cihaz
  (örneğin modu `0600` olan) açılışta bildirilir:
  `[ser2netweb] warning: uid … can't open /dev/…`.
- **Açılışta eksik bir cihaz** (açılışta takılı olmayan bir adaptör) Docker'ın container'ı
  başlatmayı reddetmesine yol açar; web arayüzü de onunla birlikte kapalı kalır. Numarası
  değişen bir adaptör (`ttyUSB0` → `ttyUSB1`) de içeride görülmez. Hot-plug ikisini de önler.
- **Hot-plug.** Cihazları listelemek yerine host'un `/dev`'ini bağlayın ve cihaz türlerine
  izin verin: `-v /dev:/dev --device-cgroup-rule='c 188:* rmw' --device-cgroup-rule='c 166:* rmw'`
  (USB seri `ttyUSB*`, USB CDC `ttyACM*`), açılıştan sonra takılan bir adaptör için de
  `--group-add <host serial GID>` (host'taki bir seri cihazın `stat -L -c %g` çıktısı:
  Debian/Ubuntu'da 20, Fedora'da 18, Arch'ta 14 — `uucp`) ekleyin; compose dosyasında bu
  çeşit var. Port listesi ve bir USB kimliğine bağlı eşlemeler de böylece yeniden takılan bir
  adaptörü görür.
- Container'lara USB aktarımı yalnızca Linux host'larda güvenilirdir (Windows/macOS'taki
  Docker Desktop'ta değil — orada ser2netweb'i doğrudan çalıştırın ya da RFC2217 üzerinden
  köprüleyin).
- Açılmayan bir port, aynı cihazı kullanan bir host servisi (ModemManager, brltty, bir
  oturum açma istemi), bir Raspberry Pi UART'ı: [`LINUX-SERIAL.md`](LINUX-SERIAL.md).

## CAN hatları

Bir SocketCAN adaptörü (`can0`, `vcan0`, …) bir cihaz dosyası değil, host'un bir ağ
arayüzüdür: container onu yalnızca host ağında görür (`--network host`, compose'da
`network_mode: host`; bunun başka neleri değiştirdiğini *Portlar ve ağ* anlatır). İmajda
isteğe bağlı CAN paketleri vardır (python-can ve DBC dosyaları için cantools). Ayrıcalıklı
yardımcı (`ser2netweb-helper.service`) Docker'da kullanılmaz ve sunucu yetkisiz bir hesapla
çalışır: arayüzün bit hızını ve modlarını host'ta, systemd-networkd ile
([`packaging/can/80-can.network`](../../packaging/can/80-can.network)) ya da
`sudo ip link set can0 type can bitrate 500000 restart-ms 100 && sudo ip link set can0 up`
ile ayarlayın; container'daki ser2netweb bunları okur ve gösterir. ser2netweb'in bunları
değiştirmeye çalışmaması için hatta formunda aynı ayarları verin ya da
*Adaptörün bit zamanlamasını ve modlarını ayarla* işaretini kaldırın.
Host ağıyla bir hattın ağ servisleri (socketcand, SLCAN, cannelloni, pcapng) doğrudan host'un
adreslerinde dinler. USB adaptörü USB/IP üzerinden ödünç vermek yardımcıyı gerektirir ve bir
container'dan yapılamaz. CAN hatlarıyla ilgili diğer her şey:
[`CAN.md`](CAN.md).

## Notlar

- **Sağlık.** İmajda bir `HEALTHCHECK` var (`ser2netweb --healthcheck` `/healthz`'e sorar;
  `config.json` yönetim arayüzü için TLS ayarlıyorsa HTTPS üzerinden, o yanıt almazsa diğer
  şemayla): arayüz yanıt verir vermez `docker ps` `healthy` gösterir — ilk açılış
  kurulumundan önce de. Kontrol
  doğrudan bağlanır; bu yüzden container'a (webhook'lar ya da SSO için) verilen
  `HTTP_PROXY` / `HTTPS_PROXY` onu etkilemez. Docker bir container'ı unhealthy olduğu için
  yeniden başlatmaz; çıkmış bir container'ı yalnızca yeniden başlatma politikası geri
  getirir. Arayüzün portu açılışta bağlanamazsa (host ağında: onu başka bir program tutuyor)
  eşlemeler çalışırken container ayakta ve `unhealthy` kalır; port boşalınca arayüz de açılır.
  Takılan bir event loop çalışan ama hiçbir şey iletmeyen bir container bırakmasın diye
  ser2netweb, loop'u 90 sn boyunca çalışmadığında kendiliğinden çıkar (thread'lerinin
  yığınları `/data/hang.log`'da), yeniden başlatma politikası da onu yeniden başlatır;
  `SER2NETWEB_LOOP_WATCHDOG` sınırı saniye cinsinden ayarlar (en az 10; `0` = kapalı). Meşgul bir
  container etkilenmez: yaklaşık bir saniye içinde loop'una döner, `docker pause` da sayılmaz.
- **Log'lar.** Her log satırı `/data/all.log`'a (10 MB'ta döndürülür, 5 eski dosya tutulur) ve
  container'ın çıktısına gider; Docker bu çıktıyı varsayılan olarak sınırsız tutar:
  `--log-opt max-size=10m --log-opt max-file=3` (compose: `logging:`) ile sınırlayın, `local`
  sürücüsünü kullanın (`--log-driver local`: sıkıştırılmış, varsayılan olarak 100 MB ile
  sınırlı) ya da ikisinden birini `/etc/docker/daemon.json`'da her container için ayarlayın.
  ser2netweb'in kendi log'larını, denetim kaydını ve yedeklerini ne kadar tutacağı Ayarlar →
  *Saklama süresi* altında ayarlanır (varsayılan olarak kapalı; rehberin
  [*Yapılandırma & durum dosyaları*](kilavuz/configuration.md) sayfasında *Saklama süresi*'ne
  bakın); container'ın çıktısını yalnızca Docker'ın ayarları belirler. Satırlar
  istemcileri ve web arayüzünün kullanıcılarını IP adresi ve kullanıcı adıyla anar (bkz.
  [PRIVACY.md](PRIVACY.md)); `-e SER2NETWEB_LOG_STDOUT=off` onları yalnızca `/data/all.log`'da
  tutar (`docker logs` o zaman yalnızca log satırı olmayanları, ör. bir açılış hatasını
  gösterir), Ayarlar → Denetim kaydı → *all.log'daki web arayüzü istekleri* de sayfa
  görüntülemelerini ya da her istek satırını dışarıda bırakabilir.
- **Saat.** Bir container'ın kendi saati yoktur: host'unkini kullanır. Host'un saatini
  senkron tutun (NTP; rehberin [*Saat senkronizasyonu*](kilavuz/service.md#saat-senkronizasyonu) bölümü):
  ser2netweb saati hiçbir zaman ayarlamaz; yanlış bir
  saat log'lara ve yedeklere yanlış zamanlar yazar, oturum açmaları ve sertifika
  kontrollerini başarısız kılar. Saat en yeni yapılandırma yedeğinden daha geri bir zamanı
  gösteriyorsa açılış log'u uyarır.
- **Saat dilimi.** `TZ` ayarlanmadıkça container UTC'de çalışır; bu yüzden log, denetim ve
  trace zamanları UTC'dir, canlı hex görünümü ise zamanlarını tarayıcının saat diliminde
  gösterir. Log ve denetim satırları bunu ofsetleriyle söyler (`2026-11-06 12:00:00+00:00`),
  trace satırları söylemez. Yerel saat için `TZ`'yi ayarlayın (`-e TZ=Europe/Istanbul` ya da
  compose'da `environment:` altında) ya da host'un saat dilimini bağlayın
  (`-v /etc/localtime:/etc/localtime:ro`).
- **Root olmayan bir kullanıcıyla çalışır.** Süreç `ser2netweb` olarak (uid/gid 10001;
  2.9.x'e kadar adı `ser2net`, uid aynı) çalışır, hiçbir zaman root olarak değil. Entrypoint
  yalnızca hesabı seçmek için root olarak başlar: root'a ait bir `/data` — root ile çalışan
  v2.8 öncesi bir imajın yazdığı bir volume — bir kez `ser2netweb`'e devredilir (log'a
  yazılır); böylece **yükseltme elle bir adım gerektirmez** — host ağında, root'un
  açabildiği 1024 altında bir port varsa bu hariç: o zaman `SER2NETWEB_LOW_PORTS=1` ekleyin
  ([Portlar ve ağ](#portlar-ve-ağ)). Başka bir kullanıcıya ait bind mount edilmiş bir klasör
  o kullanıcı olarak kullanılır, böylece klasör sahibini korur; içinde bir imajın yazdığı
  dosyalar (v2.8 öncesi imajlarda olduğu gibi root'a ya da uid 10001'e ait) önce klasörün
  sahibine verilir (log'a yazılır). `/data`'nın içine bağlanan bir volume ya da host klasörü
  (`-v /etc/letsencrypt:/data/certs`) hiçbir zaman devralınmaz. `--group-add` ile verilen
  gruplar korunur, root'un grubu korunmaz: bir kullanıcıya ama root'un grubuna ait bir klasör
  (`chown 1000 klasör`) o kullanıcı ve 10001 grubuyla kullanılır. `docker run --user …` ile
  entrypoint doğrudan o kullanıcı olarak çalışır.
- **Kaldırılmış yetkiler (capabilities).** Root'tan bu hesaba geçmek `SETUID` ve `SETGID`
  yetkilerini gerektirir; Docker'ın varsayılan kümesinde ikisi de vardır. `--cap-drop ALL`
  (compose: `cap_drop: [ALL]`) ile açılış bunu söyleyen bir satırla durur. Container'ı
  doğrudan o hesapla başlatın: `--user 10001:10001` (compose: `user:`); `/data` bu hesaba ait
  olmalıdır (yeni bir adlandırılmış volume öyledir), seri cihazların grubu için de
  `--group-add` verin. Ya da iki yetkiyi `--cap-add SETUID --cap-add SETGID` ile geri verin;
  dosyaların devralınması o zaman `CHOWN`, `DAC_OVERRIDE` ve `FOWNER`'ı da gerektirir.
- **Dosyalar devralınamadığında** (salt okunur bir bağlama, `root_squash`'lı NFS) açılış
  sürer ve ser2netweb neyi kullanamadığını söyler: okuyamadığı bir `config.json` açılışı tek
  satırla durdurur; bu satır dosyanın sahibini ve modunu, ser2netweb'in çalıştığı hesabı ve
  çözümü verir — `/data`'ya bağlanan klasör için host'ta `sudo chown -R <uid>:<gid> <folder>`
  çalıştırın; yazamadığı bir log ise bir uyarıdır.
- **Rootless Podman** kendi kullanıcınızı container'ın içinde root'a eşler: bind mount
  ettiğiniz klasör orada root'a aitmiş gibi görünür ve uid 10001'e (host'ta bir alt uid)
  devredilirdi. Container'ı `--userns=keep-id` ile başlatın (seri cihaz grubunuzu korumak
  için crun ile birlikte `--group-add keep-groups` da); ser2netweb o zaman sizin
  kullanıcınızla çalışır.
- **Kalıcılık.** `config.json`, otomatik yedekleri (`backups/`), log'lar, trace'ler
  (`traces/`) ve üretilen TLS dosyaları `/data` volume'ünde durur; eşlemeleri ve admin
  parolasını korumak için onu yedekleyin. `config.json` ve `backups/` gizli bilgileri düz
  metin olarak tutar (LDAP, OIDC, SMTP ve MQTT parolaları, MQTT istemci ve TLS anahtar
  parolaları, Microsoft 365 uygulamasının client secret'ı, webhook URL'si,
  cluster anahtarı, oturum anahtarı ve iki adımlı giriş anahtarları, arşiv hedeflerinin ve
  kartların kimlik bilgileri, uzak düğümlerin token'ları; bkz. rehberin
  [*Yapılandırma & durum dosyaları*](kilavuz/configuration.md) sayfası); bu yüzden `/data`'nın
  kopyasını bir parola kasası gibi koruyun. `/data` yazılabilir olmalıdır: `config.json`'u
  tek başına değil, dizinin tamamını bağlayın (dosya atomik olarak değiştirilir, tek dosyalık
  bir bağlama buna izin vermez). Açılış `config.json`'u yalnızca bir şey değiştiyse
  (`SER2NETWEB_*` adresi, bir şeyi dönüştürmesi gereken bir yükseltme) yeniden yazar.
- **Sıfırdan başlamak.** `docker compose down -v` container'ı, onun log'unu ve
  `ser2net-data` volume'ünü kaldırır — `config.json`, `backups/`, `all.log*`, `audit.log*`,
  `logs/`, `traces/` ve `tls/` (düz `docker run`: `docker rm -f ser2netweb` ve volume için
  `docker volume rm`; bind mount edilmiş bir klasör: container'ı durdurun, sonra klasörü
  boşaltın). Yalnızca `/data/config.json`'u silmek hesapları, ayarları ve eşlemeleri
  sıfırlar ama gerisini korur; ilk açılış kurulumunu ilk tamamlayan kişi Ayarlar'da önceki
  denetim kaydını ve yedekleri görür. Unutulan bir parola bunların hiçbirini gerektirmez:
  bkz. [İlk yönetici ve hesap kurtarma](#ilk-yönetici-ve-hesap-kurtarma).
- **İmajın reddettiği bir ayar onu durdurmaz.** `config.json` bu sürümün reddettiği bir
  değer tutuyorsa (bağlanmamış bir eşleme TLS dosyası, elle yapılmış bir düzenleme)
  container yine başlar: log her birini belirtir (`WARNING: config.json: mapping '…': …`),
  başlayabilen eşlemeler çalışır ve değer olduğu gibi tutulur. Başka değişiklikler yine
  kaydedilebilir — bir kayıt yalnızca değiştirdiği ya da eklediği şey yüzünden reddedilir —;
  bu yüzden giriş yapıp ilk fırsatta o kısmı düzeltin ya da kaldırın. Kullanılamayan bir
  `SER2NETWEB_BIND_IP` / `SER2NETWEB_PORT`, okunamayan ya da bozuk bir `config.json` ve eksik
  bir yönetim arayüzü sertifikası açılışı yine durdurur, tek satırlık bir mesajla. Container
  dışındaki bir kurulumun veri dizinini `/data`'ya taşımak: o kurulumun `tls/` klasöründe
  üretilmiş bir sertifika `/data/tls/`'te bulunur (log bunu söyler ve `config.json`
  güncellenir); göreli yazılmış TLS yolları (`tls/cert.pem`) `/data` içindeki dosyalardır.
- **TLS.** LAN'a ya da internete açmak için bir reverse proxy koyun
  ([Reverse proxy arkasında](#reverse-proxy-arkasında)) ya da `admin_ui.tls_*`'ı ayarlayın;
  ham veri köprüleri, eşleme başına TLS açılmadıkça düz metindir.
- **Bağımlılıklar** imaja PyPI'den kurulur; bu yüzden container `--no-bootstrap` ile çalışır
  (paketlenmiş `vendor/wheels` offline yolu internete kapalı host'lar içindir).
