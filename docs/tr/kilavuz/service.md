---
title: "Servis olarak çalıştırma: systemd, Windows, Docker"
description: "ser2netweb'i açılışta çalıştırın: Docker, systemd unit'leri, Windows servisi, 1024 altı portlar, aynı makinede birden çok kurulum, saat, 2.9.x'ten yükseltme."
---

**🌐 [Türkçe](service.md) · [English](../../user-guide/service.md)**

# Servis olarak çalıştırma

ser2netweb'i açılışta çalıştırmak: Docker, systemd, Windows servisi ve bunların çevresindeki ayrıntılar.

- **Docker:** resmi `Dockerfile` + `docker-compose.yml` (bkz. [Kurulum & Çalıştırma → Docker](install.md#docker) ve
  [`docs/tr/DOCKER.md`](../DOCKER.md)) — `restart: unless-stopped`, `init: true` ve
  `stop_grace_period: 180s` (durdurma isteği ser2netweb'e ulaşır, ser2netweb bu süre içinde
  kapanır: genellikle saniyeler içinde, yalnızca bir önyükleyici işi kaydederken ya da
  webhook sıfırlamalarının güç açma istekleri beklerken daha uzun —
  [Önyükleyici ortamı](bootloader.md)), `/data` volume. Düz `docker run` ile
  çalıştırıyorsanız `--restart unless-stopped --init --stop-timeout 180` ekleyin (var olan
  bir container için: `docker update --restart unless-stopped ser2netweb`).
- **Linux (systemd):** üç unit var — `ser2netweb.service` (kaynak kurulum),
  `ser2netweb-standalone.service` (Linux binary) ve şablon `ser2netweb@.service` (birden çok
  kurulum). Hepsi ser2netweb'i ayrı, yetkisiz bir kullanıcıyla (`ser2netweb`; seri portlar
  için `dialout` grubunda) çalıştırır, hata durumunda 3 sn sonra yeniden başlatır ve sandbox
  içinde tutar (salt okunur sistem, kendine ait `/tmp`, sistem çağrısı filtresi). **root ile
  çalıştırmayın.** `systemctl reload ser2netweb` (ya da `ser2netweb@<ad>`) `config.json`'u
  yeniden okur (bkz. [Yapılandırma & durum dosyaları](configuration.md)). 2.9.x'e kadar unit'lerin, kullanıcının
  ve klasörlerin adı `ser2net` idi (`ser2net.service`, `/opt/ser2net`, `/var/lib/ser2net`);
  klasik ser2net daemon'unun paketi de kendininkilere bu adları verir. Böyle bir kurulumu
  aşağıdaki *2.9.x'ten yükseltme* taşır. Arch, Manjaro ve EndeavourOS'ta seri grup `uucp`'dir
  ve `dialout` grubu yoktur (unit `status=216/GROUP` ile başlamaz): grubu
  `systemctl edit ser2netweb` ile ayarla (`[Service]`, `SupplementaryGroups=`, ardından
  `SupplementaryGroups=uucp`; `ser2netweb.service`'in yorumunda yazıyor).
  `ser2netweb-install.sh` böyle bir sistemde durur (`dialout` grubu ister): orada binary'yi
  elle kurun. Port açılmıyorsa: [`docs/tr/LINUX-SERIAL.md`](../LINUX-SERIAL.md).
  - `/opt/ser2netweb` altında *kaynak kurulum*: `packaging/systemd/ser2netweb.service`.
    ```bash
    sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo git clone https://github.com/haliskilic/ser2netweb.git /opt/ser2netweb
    sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb.service /etc/systemd/system/
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
    İlk açılış `data/` ve `lib/` dizinlerini `ser2netweb` kullanıcısı için oluşturur ve
    paketlenmiş bağımlılıkları `lib/` içine kurar (çevrimdışı). `/usr/bin/python3` olarak
    Python 3.10 ya da daha yenisi gerekir: RHEL / AlmaLinux / Rocky 8 ve 9 ile Debian 11'de
    `ExecStart=` satırını daha yeni bir yorumlayıcıya yönlendirin (RHEL: `dnf install
    python3.11`, ardından `/usr/bin/python3.11`) ya da binary'yi kullanın.
  - *Standalone binary*: `ser2netweb-standalone.service` (her release'e eklenir, `packaging/systemd/`
    altında da var), `ser2netweb.service` adıyla kurulur; verisi systemd'nin oluşturduğu
    `/var/lib/ser2netweb` içindedir. Hepsini `ser2netweb-install.sh` (o da her release'e
    eklenir) yapar: `ser2netweb-linux-x64` (ya da `-arm64`), `ser2netweb-standalone.service`,
    `ser2netweb-install.sh` ve `SHA256SUMS` dosyalarını bir klasöre indirin, sonra
    ```bash
    sudo sh ser2netweb-install.sh                         # web arayüzü 127.0.0.1:8080'de
    sudo sh ser2netweb-install.sh --listen 0.0.0.0:8080   # ya da ağda (orada TLS kullanın)
    ```
    Dosyaları `SHA256SUMS`'a karşı ve binary'nin bu makinede çalıştığını denetler,
    `ser2netweb` kullanıcısını ve `/var/lib/ser2netweb`'i oluşturur, binary'yi
    `/usr/local/bin/ser2netweb`, unit'i `/etc/systemd/system/ser2netweb.service` olarak kurar,
    servisi etkinleştirip başlatır ve yanıt verene kadar bekler. Bir admin'in Ayarlar →
    *Güncellemeler*'de seçtiği yeni sürümü kuran güncelleyicinin unit'leri de onunla gelir
    (*Güncellemeler*, *Linux binary'si: güncelleyici*; `--no-self-update` onları kurmaz).
    Yükseltmek için yeni sürümle yeniden çalıştırın (veri kalır; CAN hatlarının çalışan root
    yardımcısı `ser2netweb-helper.service` de yeniden başlatılır); `--uninstall` servisi,
    güncelleyiciyi, bu yardımcıyı ve binary'yi kaldırır (veri ve kullanıcı kalır). Başka bir
    `ser2netweb.service`'i (bir paketinkini, `/opt/ser2netweb`'teki
    bir kaynak kurulumunkini) siz onu durdurup `--replace-unit` vermedikçe gizlemez; `/tmp`'nin
    `noexec` ile bağlı olduğu yerde binary'nin kendini `/var/cache/ser2netweb`'e açmasını
    sağlar (bir drop-in). `--root DIR` dosyaları yalnızca DIR altına hazırlar. Elle aynısı:
    ```bash
    sudo install -m 0755 ser2netweb-linux-x64 /usr/local/bin/ser2netweb
    sudo useradd --system --user-group --home-dir /var/lib/ser2netweb -M -s /usr/sbin/nologin ser2netweb
    sudo cp ser2netweb-standalone.service /etc/systemd/system/ser2netweb.service
    sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
    ```
  - *`.deb` / `.rpm` paketi* (*Linux paketleri*): binary'nin unit'i
    `/usr/lib/systemd/system/ser2netweb.service` olarak `/usr/bin/ser2netweb` ile, hesap ve
    `/var/lib/ser2netweb` onunla birlikte kurulur; `sudo systemctl enable --now ser2netweb`
    başlatır. Aşağıdakiler (`systemctl edit`, `sudo -u ser2netweb …`) onun için de geçerlidir.
  - Web arayüzü, aksi söylenmedikçe `127.0.0.1:8080`'de dinler. Ağdan erişmek için
    `sudo systemctl edit ser2netweb` çalıştırıp aşağıdaki satırları ekleyin (ağ adresinde TLS
    kullanın, bkz. [Güvenlik](security.md)) ve `sudo systemctl restart ser2netweb` yapın:
    ```ini
    [Service]
    Environment=SER2NETWEB_BIND_IP=0.0.0.0 SER2NETWEB_PORT=8080
    ```
    İlk parolayı tarayıcıda ya da `--set-password` ile belirleyin (Güvenlik altındaki
    tablo). Bu tür komutları `ser2netweb` kullanıcısıyla çalıştırın (`sudo -u ser2netweb …`):
    hesap komutları (`--set-password`, `--sign-out-all`, `--reload`) root ile çalıştırılınca
    kendiliğinden veri dizininin sahibine geçer, ama root ile bir açılış ya da
    `--reconfigure` servisin okuyamayacağı dosyalar bırakır. Log'lar:
    `journalctl -u ser2netweb` ve veri dizinindeki `all.log`.
  - Birden çok kurulum için: `packaging/systemd/ser2netweb@.service` şablonu (aşağıda).
  - İsteğe bağlı: `packaging/systemd/ser2netweb.service.d/notify.conf` drop-in'i (`Type=notify`,
    `WatchdogSec=120`) systemd'nin ser2netweb'i ancak eşlemeleri çalışıp arayüzü dinlemeye
    başladığında (ya da yeniden denemeye geçtiğinde) başlamış saymasını ve event loop'u yanıt
    vermeyi bırakınca yeniden başlatmasını sağlar. Ne unit'ler ne `ser2netweb-install.sh` onu
    kurar, release dosyası da değildir (kaynak ağacından alın):
    ```bash
    sudo mkdir -p /etc/systemd/system/ser2netweb.service.d
    sudo cp packaging/systemd/ser2netweb.service.d/notify.conf /etc/systemd/system/ser2netweb.service.d/
    sudo systemctl daemon-reload && sudo systemctl restart ser2netweb
    ```
    (bir örnek için: `ser2netweb@.service.d`). 2.9.0'dan eski bir sürüme dönmeden önce
    kaldırın: eski sürümler hazır olduğunu bildirmez.
- **Windows:** ek bir program gerekmez. Yönetici olarak açılmış bir komut isteminde:
  ```bat
  ser2netweb-windows-x64.exe --install-service
  ```
  Exe kendini `C:\Program Files\ser2netweb\` altına kopyalar (yalnızca yöneticilerin
  değiştirebildiği bir yer; böylece sıradan bir kullanıcı, servisin SYSTEM olarak
  çalıştırdığı dosyayı değiştiremez) ve verisini `C:\ProgramData\ser2netweb\` altında
  tutar (ikisini de yalnızca SYSTEM ve Administrators değiştirebilir).
  Servis (`ser2netweb`) açılışta başlar, kullanıcı oturumu gerektirmez (LocalSystem), çökerse
  ya da hatayla çıkarsa 5 sn sonra yeniden başlar; arayüz adresi ilk kurulumda konsolda
  sorulur. Kaldırmak: `--uninstall-service` (veri klasörü yapılandırma, yedekler, log'lar,
  denetim kaydı ve trace'lerle birlikte kalır: son satır klasörü ve içinde başka ne olduğunu
  yazar, silmeden önce bakın);
  birden fazla örnek için `--service-name`. Durdur/başlat: `sc stop ser2netweb` /
  `sc start ser2netweb` ya da *Hizmetler* (services.msc). Yeni bir exe ile
  `--install-service`'i yeniden çalıştırmak servisi yerinde yükseltir ve servisin kullandığı
  veri klasörünü korur. 2.x'in servisi (`ser2net` adlı; `C:\Program Files\ser2net\` ve
  `C:\ProgramData\ser2net\`) varken aynı komut onu taşır: durdurur, `ser2netweb`'i kurar
  (veri 2.x'in varsayılan yerindeyse onu `C:\ProgramData\ser2netweb\`'e taşır), yeni servis
  çalışınca eskisini siler, çalışmazsa her şeyi geri alır; eski güvenlik duvarı kuralının
  ardından yenilenmesi gerekir ([docs/tr/WINDOWS.md](../WINDOWS.md#2xten-yükseltme-ser2net-adlı-servis), *2.x'ten
  yükseltme*).
  Servis arayüzü dinlemeye başlayınca *Çalışıyor* durumuna geçer (o zamana kadar
  *Başlatılıyor*); böylece `--install-service`, başlarken duran bir servisi başarılı
  saymaz, çıkış kodunu ve nereye bakılacağını yazar.
  Başka hostlardan erişmek için gereken güvenlik duvarı kuralı, adres
  değişimi, yükseltme ve imzasız derlemelerdeki SmartScreen uyarısı için
  **[`docs/tr/WINDOWS.md`](../WINDOWS.md)**. Üretimde servisi kullanın: konsol penceresi
  kapatılabilir ya da oturum kapanabilir. Konsol penceresine tıklamak (QuickEdit) çıktıyı
  Esc ya da Enter'a basılana kadar duraklatır; ser2netweb bu sırada iletmeye devam eder,
  yalnızca konsol satırları bekler (bir sınırdan sonra düşürülür ve sayılır; `all.log`
  hepsini tutar).
- **Açılış sırası:** önce yönetim arayüzü hazırlanır. TLS çifti yüklenemezse açılış, hiçbir
  seri port açılmadan durur (nedeni `all.log`'da); böylece yeniden başlatma politikası
  DTR'ye duyarlı kartları döngüde resetleyemez. Arayüzün portu eşlemeler başlamadan
  alınır: arayüzün adres ve portundaki bir eşleme arayüzü engellemek yerine `error` gösterir.
  Arayüzün kendi adresi kullanılamazsa (portu başka bir program tutuyor ya da IP açılışta
  henüz atanmamış) eşlemeler yine başlar, arayüz en fazla 30 sn arayla yeniden dener
  (`all.log` bunu yazar). Arayüzün TCP adres ve portuna bir eşleme, keşif açıkken cluster'ın
  keşif portuna da bir UDP eşleme kaydedilemez (form, REST API, cluster, içe aktarma; kopyanın
  portu bunları atlar).
- **Takılan event loop yeniden başlatılır.** Tüm eşlemeler ve web arayüzü tek bir event
  loop'ta çalışır. Bir çağrı onu bloklarsa ser2netweb 90 sn sonra her thread'in yığınını veri
  klasöründeki `hang.log`'a yazar ve çıkar (kod 70); yeniden başlatma politikası (Docker,
  systemd, Windows servisi) onu yeniden başlatır, sonraki açılış dosyayı `hang.log.1`
  olarak saklar ve `all.log`'a yazar. Süreyi `SER2NETWEB_LOOP_WATCHDOG=<saniye>` (en az 10) değiştirir,
  `0` kapatır. 90 sn, meşgul bir örneğin loop'una dönmesi için gerekenin (yaklaşık bir
  saniye) çok üstündedir; uykuya geçen bir makine ya da duraklatılan bir container
  sayılmaz. `/metrics` loop gecikmesini verir (`ser2net_event_loop_lag_seconds`).
  `/healthz` loop çalıştığı sürece `ok` yanıtı verir ve yalnızca bir canlılık kontrolüdür:
  Docker yanıt vermeyen bir container'ı *unhealthy* olarak işaretler ama bunun için hiçbir
  şeyi yeniden başlatmaz; Kubernetes'te meşgul bir ana pay bırakan bir liveness probe
  olarak kullanın, ör. `livenessProbe: {httpGet: {path: /healthz, port: 8080},
  periodSeconds: 30, timeoutSeconds: 5, failureThreshold: 4}` (TLS ile `scheme: HTTPS`).
- **Çok sayıda eşleme:** çalışan bir eşleme yaklaşık üç dosyayı açık tutar (seri portu,
  dinleyicisi ve log'u), bağlı her istemci için bir tane daha. ser2netweb açılışta yumuşak
  açık dosya sınırını sert sınıra doğru yükseltir (en fazla 65536) ve sonucu log'a yazar
  (`open files: …`); systemd unit'i `LimitNOFILE=65536` ayarlar, Docker'daki düşük bir
  sert sınır `--ulimit nofile=65536` ile yükseltilir. Yapılandırılan eşlemeler sınıra
  yaklaşınca açılış log'unda bir uyarı çıkar.
- **Windows'ta çok sayıda bağlantı:** ser2netweb'in orada kullandığı event loop (`select()`) en
  fazla 512 soketi izler (dinleyiciler, istemciler, arayüz bağlantıları). Bu sınıra
  yaklaşınca yeni bağlantılar log'a bir satır yazılarak reddedilir ve servis çalışmaya
  devam eder. `SER2NETWEB_WINDOWS_LOOP=proactor` ortam değişkeni (servis için: sistem ortam
  değişkeni) böyle bir sınırı olmayan proactor loop'una geçirir; yeni olduğundan,
  güvenmeden önce seri zamanlamayı (ör. Modbus RTU) onunla deneyin. Kullanılan loop açılış
  log'unda yazar.
- **Windows'ta seri yazmalar** Linux'taki gibi cihazı bekler: port başına sürücüye bir anda en
  fazla 8 KiB verilir, böylece ağdan hızlı gönderen biri sürücünün kuyruğunu doldurmak yerine
  seri hattın hızına yavaşlatılır. Bir saniyedir trafiği olmayan bir port 0,5 ms yerine
  10 ms'de bir yoklanır, veri gelir ya da gider gitmez yeniden 0,5 ms'de bir (bir isteğin
  yanıtı gecikmez). Bir seri sürücü bununla sorun çıkarırsa
  `SER2NETWEB_WINDOWS_SERIAL=pyserial` (servis için: sistem ortam değişkeni) pyserial'ın kendi
  yazma biçimine (hız denetimi olmadan) döner; lütfen adaptörü ve sürücüyü bildirin.

## 2.9.x'ten yükseltme

Unit'lerin, kullanıcının ve klasörlerin adı değişti; veri olduğu
gibi kalır (Prometheus metrik adları, `config.json` ve cluster protokolü de değişmedi).
Klasik ser2net daemon'unun `ser2net.service`'ine dokunmayın (paketi
`/usr/lib/systemd/system` altındadır); yalnızca bu projenin eski bir kurulumunun
`/etc/systemd/system`'e koyduklarını kaldırın.

- *`ser2net-install.sh` ile kurulan binary*: yeni sürümün dosyalarını (yukarıdaki gibi)
  indirip `sudo sh ser2netweb-install.sh` çalıştırın. 2.9.x'in `ser2net.service`'ini
  içeriğinden tanır (asla yalnızca adından değil: klasik daemon'unkinin adı da bu),
  durdurup devre dışı bırakır, `/var/lib/ser2net`'i yeni `ser2netweb` kullanıcısı için
  `/var/lib/ser2netweb`'e taşır, `--listen` adresini korur ve eski unit'e ait drop-in'lerinizi
  de taşır (eski adlar için kontrol edin); yeni servis yanıt verince eski unit'i ve
  `/usr/local/bin/ser2net`'i (yalnızca 2.9.x'in binary'si olduğunu söylüyorsa) kaldırır.
  `/var/lib/ser2netweb`'de de veri varsa hiçbir şeyi değiştirmez; tanımadığı bir
  `ser2net.service`'e dokunmaz. `ser2net` kullanıcısı kalır; `--remove-old-user` onu
  kaldırır, ama klasik daemon kuruluyken ya da onunla çalışan bir şey varken yine de
  bırakır. Yeni servis açılmazsa script 2.9.x'e nasıl dönüleceğini yazar.
- *`/opt/ser2net`'te `ser2net.service` ile çalışan kaynak kurulum*: ya olduğu gibi bırakın
  (`ser2net.py` 3.x'i de başlatır; `sudo git -C /opt/ser2net pull` ve
  `sudo systemctl restart ser2net` onu eski adlarla yükseltir), ya da taşıyın:
  ```bash
  sudo systemctl disable --now ser2net
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/data /opt/ser2netweb/lib
  sudo rm /etc/systemd/system/ser2net.service      # yalnızca bu kurulumun unit'i
  sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb.service /etc/systemd/system/
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb
  ```
  `systemctl edit ser2net` ile yapılmış drop-in'ler (dinleme adresi, `uucp`, 1024 altı
  portlar) `/etc/systemd/system/ser2net.service.d/` altındadır: önce onları taşıyın
  (`sudo mv /etc/systemd/system/ser2net.service.d /etc/systemd/system/ser2netweb.service.d`).
- *`ser2net@.service` kurulumları* tek bir kaynak kurulumu paylaşır; yeni unit onu
  `/opt/ser2netweb`'de, `ser2netweb` kullanıcısıyla bekler. Bu yüzden önce hepsini durdurun,
  sonra kaynak kurulumu taşıyıp paketlenmiş bağımlılıkları bir kez kurun (yeni unit
  `--no-bootstrap` ile başlar). `ser2net.service` de bu kaynak kurulumdan çalışıyorsa bu
  kurulumları durdurun (ilk satır), onu taşıyan yukarıdaki maddeyi uygulayın ve buradaki
  `useradd` ile `mv` satırlarını atlayın:
  ```bash
  sudo systemctl disable --now ser2net@line1 ser2net@line2    # hepsi
  sudo useradd --system --user-group --home-dir /opt/ser2netweb -M -s /usr/sbin/nologin ser2netweb
  sudo mv /opt/ser2net /opt/ser2netweb && sudo git -C /opt/ser2netweb pull
  sudo install -d /opt/ser2netweb/lib
  sudo chown -R ser2netweb:ser2netweb /opt/ser2netweb/lib
  sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py
  sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb@.service /etc/systemd/system/
  ```
  Ardından her biri için (burada `line1`):
  ```bash
  sudo mkdir -p /var/lib/ser2netweb /etc/ser2netweb
  sudo mv /var/lib/ser2net/line1 /var/lib/ser2netweb/line1
  sudo mv /etc/ser2net/line1.env /etc/ser2netweb/line1.env    # varsa
  sudo systemctl daemon-reload && sudo systemctl enable --now ser2netweb@line1
  ```
  systemd taşınan klasörü ilk açılışta `ser2netweb` kullanıcısına verir
  (`StateDirectory=`). `/etc/ser2net/` klasik daemon'un da klasörüdür: yalnızca
  `<ad>.env` dosyalarını taşıyın. Hiç kurulum kalmayınca `sudo rm
  /etc/systemd/system/ser2net@.service`.
- Eski `ser2net` kullanıcısı, artık onunla çalışan bir şey kalmayınca silinebilir
  (`sudo userdel ser2net`); klasik ser2net daemon'u kuruluysa silmeyin: paketi de bu adda
  bir hesap kullanıyor olabilir.

## 1024 altı portlar

**1024 altı portlar** (Modbus/TCP'nin 502'si, 80 ya da 443'te web arayüzü): Linux bu
portlarda yalnızca root'un ya da `CAP_NET_BIND_SERVICE` yetkisi olan bir sürecin
dinlemesine izin verir; iki unit de ser2netweb'i yetkisiz bir kullanıcıyla çalıştırır. Böyle
bir porttaki eşleme panoda bir ipucuyla başarısız olur, 1024 altındaki bir admin arayüzü
portu için açılışta uyarı çıkar (web arayüzü başlayamaz). İzin vermek için servise
yalnızca bu yetkiyi `sudo systemctl edit ser2netweb` ile verin, ardından
`sudo systemctl restart ser2netweb`:
```ini
[Service]
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
```
Unit'lerdeki `NoNewPrivileges=true` ile çalışır; eşleme düzenleyebilen herkes bundan sonra
1024 altındaki boş her portta dinleyebilir. python3'e `setcap cap_net_bind_service=+ep`
işe yaramaz (`NoNewPrivileges` dosya yetkilerini yok sayar) ve bu hakkı makinedeki her
Python programına verir. Ya da 1024 ya da üstünde bir port kullanın. Host ağında Docker:
`SER2NETWEB_LOW_PORTS=1` ([`docs/tr/DOCKER.md`](../DOCKER.md#portlar-ve-ağ)).

## Aynı makinede birden çok kurulum

Her kurulumun kendine ait olması gerekenler:

- **veri klasörü** (`--data-dir`): aynı klasördeki ikinci bir ser2netweb açılışta durur. Yeni
  bir kurulum için veri klasörünü kopyalamayın — kopyanın cluster kimliği (filo görünümü o
  zaman "bu kurulumun bir kopyası" uyarısı gösterir) ve oturum anahtarı aynıdır: yeni
  kurulumu boş başlatıp eşlemeleri içe aktarın (**Ayarlar → Eşlemeleri dışa / içe aktar**).
  Klasörü başka bir kurulumunkinin içinde duran bir kurulum (`C:\ProgramData\ser2netweb\`
  altındaki adlandırılmış bir Windows servisi, bir paketin `/var/lib/ser2netweb` klasörünün
  yanında `ser2netweb@<ad>`) o kurulumun kendisi için tuttuğu bir klasörün adını alamaz
  (`backups`, `bootenv`, `can`, `history`, `jobs`, `logs`, `tls`, `traces`, `transfers`,
  `updates`, `admin-requests`): öteki, bu kurulumun dosyalarını kendi artıkları sanıp siler.
  `--install-service` böyle bir adı reddeder; systemd'de başka bir adı kendiniz seçin.
- **web arayüzü portu:** konsoldaki seçici (ilk açılış, `--reconfigure`,
  `--install-service`) önerdiği portu dener; başka bir program (başka bir kurulum) onu
  kullanıyorsa bunu söyler ve ilk boş portu önerir; elle yazdığınız seçim yine kabul
  edilir. Terminalsiz bir ilk açılış (servis, container) portunu korur ve uyarıyı log'a
  yazar. Portu dolu olan arayüz eşlemelerini yine başlatır ve port boşalana kadar dener.
  Seçici olmadan: `SER2NETWEB_BIND_IP` + `SER2NETWEB_PORT`.
- **eşleme portları ve seri cihazlar:** bir TCP/UDP portu ve bir seri cihaz tek bir
  kuruluma aittir. Portunu ya da cihazını başka bir program tutarken kaydedilen eşleme
  saklanır ve arayüz neden başlamadığını söyler; yeniden denenir ve portu boşalınca
  başlar.
- **ad:** **Ayarlar → Yönetim arayüzü → Bu kurulumun adı** (ya da `SER2NETWEB_NODE_NAME`) —
  bildirimler, tarayıcı sekmesi, üst bar ve filo görünümü hangi kurulum olduğunu söyler.
- içe aktarılan, MQTT'ye yayın yapan eşlemelerin kendi **id**'leri olmalı: ayarlanmış bir
  client id ve Sparkplug edge node id'si (boşsa eşlemenin adı) — broker, id'sini başka bir
  istemcinin aldığı istemcinin bağlantısını keser, bir grupta aynı id'li iki Sparkplug
  düğümü de host uygulamasını şaşırtır.

Tarayıcı, farklı portlardaki kurulumların (`http://host:8080`, `http://host:8081`)
oturumlarını ayrı tutar; 2.8 ve öncesi bir host adı başına tek oturum paylaşıyordu, onlara
farklı host adlarıyla (IP adresi ve ad) ya da ayrı tarayıcı profilleriyle girin.

- **Windows:** `ser2netweb-windows-x64.exe --install-service --service-name line2`
  (verisi `C:\ProgramData\ser2netweb\line2` altında) (ve her servis için bir güvenlik duvarı
  kuralı: [docs/tr/WINDOWS.md](../WINDOWS.md)).
- **Linux (systemd):** `packaging/systemd/ser2netweb@.service` şablonu her ad için bir kurulum
  çalıştırır; verisi `/var/lib/ser2netweb/<ad>` altında, adresi `/etc/ser2netweb/<ad>.env`
  içinde durur (`SER2NETWEB_BIND_IP=0.0.0.0`, `SER2NETWEB_PORT=8081`); kurulum adı
  bildirimlerdeki adı olur. Unit'i ve paketlenmiş bağımlılıkları bir kez, bağımlılıkları her
  yükseltmeden sonra da yeniden kurun (kurulumlar `--no-bootstrap` ile başlar ve `lib/`
  güncel değilken açılış log'ları uyarır):
  ```bash
  sudo cp /opt/ser2netweb/packaging/systemd/ser2netweb@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo install -d -o ser2netweb -g ser2netweb /opt/ser2netweb/lib
  sudo -u ser2netweb python3 /opt/ser2netweb/bootstrap.py        # her yükseltmeden sonra yeniden
  sudo systemctl enable --now ser2netweb@line1 ser2netweb@line2
  ```
  (2.9.x'in `ser2net@.service` kurulumları: Servis olarak çalıştırma altında *2.9.x'ten
  yükseltme*.)
- **Docker:** her kurulum için ayrı bir container; her birinin kendi volume'ü,
  `container_name`'i ve yayınlanan portları (`8081:8080`), adı için de `SER2NETWEB_NODE_NAME`
  (ya da `hostname:`) ([docs/tr/DOCKER.md](../DOCKER.md)).

## Saat senkronizasyonu

ser2netweb her tarihi sistem saatinden alır ve saati hiçbir zaman ayarlamaz (systemd unit'inin
sistem çağrısı filtresi buna izin vermez). Yanlış bir saat `all.log`, `audit.log`, trace'ler ve
yedek adlarına yanlış zaman yazar; 15 günlük log kırpmasında ve bir saklama süresi ayarlıysa
eski log'ların ve yedeklerin silinmesinde yanlış satırların ya da yedeklerin kalmasına veya
silinmesine yol açabilir (en yeni 50 yedek adlarına göre seçilir, geri giden saat bunu
değiştirmez);
tarih kontrollerini de bozar: oturumlar, iki adımlı giriş kodları, SSO ve TLS sertifikaları
(MQTT, SMTP, webhook'lar, SSO ve saat yanlışken üretilmiş bir self-signed sertifika). Bir
şeyin ne kadar süredir çalıştığı (uptime, bağlantı süreleri, cluster'ın eş listesi) hiçbir
saat atlamasından etkilenmeyen bir saatle ölçülür.

**ser2netweb çalışırken ayarlanan saat** (elle, geç yetişen saat senkronizasyonuyla, bir VM
ana makinesi tarafından) fark edilir: sistem saati 5 saniyede bir, hiçbir atlamadan
etkilenmeyen bir saatle karşılaştırılır; 1 saniye ya da daha büyük bir sıçrama yönü ve
büyüklüğüyle `all.log`'a yazılır, denetim kaydına işlenir (`clock_step`; dakikada en fazla
bir satır, kaç tane daha olduğunu da söyler), çalışan her trace'te zamanların sıçradığı yere
bir `!!` satırıyla işaretlenir, `/metrics`'te sayılır (`ser2net_clock_steps_total`;
`/api/v1/status` içinde `clock_steps`) ve isteğe bağlı **Sistem saati değiştirildi**
bildirimi olarak gönderilir. NTP'nin saati yavaşça kaydırması atlama sayılmaz, uykudan ya
da hazırda bekletmeden uyanma da: karşılaştırma saati uykuda geçen süreyi de sayar (Linux'ta
`CLOCK_BOOTTIME`, macOS'te `CLOCK_MONOTONIC`, Windows'ta `GetTickCount64`).

- **Linux:** `systemd-timesyncd` ya da `chrony` çalışsın ve makinenin ulaşabildiği bir NTP
  sunucusuna baksın; internete kapalı bir tesis ağında yerel bir sunucuya (bir router, bir
  domain controller, bir GPS zaman sunucusu): `/etc/systemd/timesyncd.conf` içinde
  `NTP=10.0.0.1` ya da `/etc/chrony/chrony.conf` içinde `server 10.0.0.1 iburst`. Saatin
  senkron olup olmadığını `timedatectl` gösterir.
- **Raspberry Pi ve RTC'si olmayan diğer kartlar** (Pi 3/4; Pi 5'in RTC'si pil ister): NTP
  yanıt verene kadar saat geçmişte bir zamandan başlar. `fake-hwclock` (Raspberry Pi OS'ta
  kurulu gelir) açılışta en azından son kaydedilen zamanı geri getirir; bir RTC modülü
  gerçek zamanı korur.
- **Windows:** Windows Time hizmeti: `w32tm /config /manualpeerlist:10.0.0.1
  /syncfromflags:manual /update`, ardından `w32tm /resync`; kaynağını `w32tm /query /status`
  gösterir. Domain üyesi bir makine zamanını domain controller'lardan alır.
- **Docker:** container host'un saatini kullanır: host'u senkron tutun. (Saat dilimi
  ayrıdır: `TZ`, bkz. [`docs/tr/DOCKER.md`](../DOCKER.md).)
- **Açılışta saati beklemek:** systemd unit'i ağı bekler, saat senkronunu beklemez; NTP
  sunucusu olmayan bir ağda ser2netweb aksi hâlde hiç başlamazdı. Yine de beklemek için
  `systemd-time-wait-sync.service`'i etkinleştirin ve `systemctl edit ser2netweb` ile
  `After=time-sync.target` ve `Wants=time-sync.target` ekleyin.
- **ser2netweb neyi kontrol eder:** saat en yeni yapılandırma yedeğinden, `config.json`'un son
  değişikliğinden ya da bu sürümün yapıldığı tarihten gerideyse açılış log'una bir WARNING
  yazılır. Ayarlar → *Yönetim arayüzü* sunucunun saatini (UTC ve saat dilimiyle yerel saat),
  admin'ler için aynı uyarıyı ve bu tarayıcının saati sunucununkinden 2 dakikadan fazla
  farklıysa bir not gösterir.

---

**Sonraki:** [Güncellemeler](updates.md) · **İlgili:** [Kurulum & Çalıştırma](install.md) · [Komut satırı seçenekleri ve ortam değişkenleri](command-line.md) · [Yapılandırma & durum dosyaları](configuration.md) · [Windows](../WINDOWS.md) · [Docker](../DOCKER.md)
