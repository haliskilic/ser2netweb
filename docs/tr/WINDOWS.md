**🌐 [Türkçe](WINDOWS.md) · [English](../WINDOWS.md)**

# Windows'ta ser2netweb

Standalone `ser2netweb-windows-x64.exe`'yi arka planda bir servis olarak ya da etkileşimli
çalıştırmak. Exe her şeyi içinde taşır (Python, OpenSSL, VC++ runtime, MQTT /
LDAP / OIDC) — Python kurmak gerekmez.

## Nereye kurulur

Exe'yi **yalnızca yöneticilerin değiştirebildiği** bir yere kurun ve veri klasörünü ayrı
tutun:

| | Yol | Neden |
|---|---|---|
| Program (exe) | `C:\Program Files\ser2netweb\ser2netweb.exe` | yalnızca yöneticiler değiştirebilir; böylece standart bir kullanıcı servisin SYSTEM olarak çalıştırdığı exe'yi değiştiremez |
| Veri | `C:\ProgramData\ser2netweb\` | yapılandırma, log'lar, yedekler, TLS — başkalarına kapalı tutulur, servis yazabilir |

(2.9.x'e kadar servisin, klasörlerin ve exe'nin adı `ser2net` idi: aşağıda *2.x'ten
yükseltme*.)

Servisi standart bir kullanıcının yazabildiği bir klasörden **çalıştırmayın** (örneğin `C:\`
ya da `D:\` kökünde oluşturduğunuz bir klasör ya da `Downloads` (İndirilenler) klasörünüz).
Windows 10/11'de bunlar oturum açmış her kullanıcıya *Değiştirme* izni verir; o kullanıcı da
exe'yi değiştirip servise kendi kodunu SYSTEM olarak çalıştırtabilir.

`--install-service`'i standalone exe'den çalıştırdığınızda exe **kendini sizin için
`C:\Program Files\ser2netweb\` altına kopyalar** ve servisi oradan kaydeder; böylece
indirdiğiniz exe'yi herhangi bir yerden çalıştırabilirsiniz. Yeni bir servis, `--data-dir`
vermedikçe verisini `C:\ProgramData\ser2netweb\` altında tutar.

Bir pip / pipx kurulumu (`pipx install ser2netweb`, PyPI) servis olamaz: Python'unu ve
paketlerini kullanıcı değiştirebilir (bir pipx ortamı kullanıcı profilinde durur), bu yüzden
`--install-service` orada reddeder. Aşağıdaki gibi bir konsol penceresinde, verisi
`%LOCALAPPDATA%\ser2netweb\` altında olarak çalışır; servis için standalone exe'yi kullanın.

İki klasörün de sahibi sonunda *Administrators* olur ve onları yalnızca SYSTEM ile
Administrators değiştirebilir (Users programı okuyup çalıştırabilir) — yönetici olarak
açılmamış bir komut isteminde sizin kendi hesabınız bile değiştiremez, çünkü yönetici
yetkisi olmadan çalıştırdığınız bir program servisin SYSTEM olarak çalıştırdığı şeyi
değiştirememelidir. Bu yüzden ser2netweb'i servisin veri klasörüyle yalnızca yönetici olarak
açılmış bir komut isteminden ve servis durmuşken çalıştırın (ya da `--set-password`'u, servis
çalışırken de); klasörün izinlerini olduğu gibi bırakır. Yeni bir servis, başka bir hesaba ait
dosyalar içeren bir veri klasörünü devralmaz (standart bir kullanıcı `C:\ProgramData` içinde
klasör oluşturabilir): klasörü kontrol edip silin ya da sahipliğini alın ve yeniden kurun.

## winget, Scoop ve Chocolatey

Paket yöneticileri her sürümün aynı `ser2netweb-windows-x64.exe`'sini kurar (sürümün
`SHA256SUMS`'undaki SHA-256'ya karşı denetleyerek), onu `PATH`'e `ser2netweb` olarak koyar ve
günceller:

```powershell
winget install haliskilic.ser2netweb          # winget upgrade haliskilic.ser2netweb
scoop bucket add haliskilic https://github.com/haliskilic/scoop-bucket
scoop install haliskilic/ser2netweb           # scoop update ser2netweb
choco install ser2netweb                      # choco upgrade ser2netweb (choco gibi yönetici olarak)
```

Programın klasörü paket yöneticisinindir: Chocolatey onu her yükseltmede değiştirir, makine
genelindeki bir klasör de (`winget install --scope machine`, Chocolatey'ninki) yalnızca
yöneticiler içindir. Bu yüzden ser2netweb bu klasörü tanır (`ser2netweb --about`
`Build: standalone executable, winget package` ya da Scoop ya da Chocolatey der) ve verisini
başka bir yerde tutar, nerede olduğunu `ser2netweb --help` söyler; `--data-dir` her zamanki
gibi başka bir klasör seçer:

| | Program | Veri (`config.json`, yedekler, log'lar, trace'ler) |
|---|---|---|
| winget | `%LOCALAPPDATA%\Microsoft\WinGet\Packages\haliskilic.ser2netweb_Microsoft.Winget.Source_8wekyb3d8bbwe\` | onu çalıştıran hesabın `%LOCALAPPDATA%\ser2netweb\` klasörü |
| Scoop | `~\scoop\apps\ser2netweb\current\` | `~\scoop\persist\ser2netweb\data\`: manifest exe'nin yanındaki `data\`'yı kalıcı tutar (persist), böylece güncellemeler onu korur; `scoop uninstall --purge ser2netweb` onu siler |
| Chocolatey | `C:\ProgramData\chocolatey\lib\ser2netweb\tools\` | onu çalıştıran hesabın `%LOCALAPPDATA%\ser2netweb\` klasörü |

- winget'teki ilk sürüm olan **ser2netweb 3.0.0** bundan öncedir ve verisini winget'in paket
  klasöründe, exe'nin yanındaki `data\` içinde tutar. winget'in yükseltmeleri o klasörü
  olduğu gibi bırakır ve sonraki bir sürüm, içinde `config.json` olan oradaki bir `data\`'yı
  kullanmayı sürdürür; `%LOCALAPPDATA%\ser2netweb`'e geçmek için ser2netweb durmuşken
  klasörü oraya taşıyın. (`winget uninstall --purge` paket klasörünü, veri dahil, siler.)
  Chocolatey, klasörünü tanıyan ilk sürümü alır; 3.0.0 oraya gönderilmez.
- **Windows servisi olarak:** yönetici olarak açılmış bir komut isteminden
  `ser2netweb --install-service`, indirilen exe'deki gibi çalışır: exe'yi
  `C:\Program Files\ser2netweb\`'e kopyalar ve servisi oradan, verisi
  `C:\ProgramData\ser2netweb\` altında olarak çalıştırır. Paket yöneticisinin yükseltmeleri
  o kopyaya ulaşmaz; bu yüzden `winget upgrade`, `scoop update` ya da `choco upgrade`'den
  sonra `ser2netweb --install-service`'i yeniden çalıştırın (servisi yerinde yükseltir, bkz.
  *Servisi yükseltme*; bir `ser2netweb` servisi varsa Chocolatey'nin kurulumu bunu size
  hatırlatır). Paketi kaldırmadan önce `ser2netweb --uninstall-service`'i çalıştırın
  (servisin veri klasörü kalır). Yönetici komut isteminin `PATH`'inde `ser2netweb` olmalıdır:
  winget ve Scoop onu sizin hesabınızın `PATH`'ine koyar; bu yüzden komut istemini aynı
  hesapla yönetici olarak açın ya da exe'nin tam yolunu verin.
- **Chocolatey'nin yükseltmesi ya da kaldırması**, paketten (bir konsol penceresinde)
  başlatılmış bir `ser2netweb`'i durdurur, çünkü Windows çalışan bir programın dosyasını
  kilitli tutar; kendi kopyasını çalıştıran servise dokunulmaz.
- Paket yöneticileri exe'yi kendileri indirir ve SHA-256'sını denetler; yine de bu, sürümün
  imzasız exe'sidir (aşağıda *İmzasız derlemeler ve SmartScreen*).

## Konsol penceresinde ya da servis olarak

Exe bir konsol penceresinde de çalışır (çift tıklayarak ya da bir komut isteminden); denemek
için kullanışlıdır. Üretim için servisi kurun: açılışta başlar ve kimsenin oturum açmasını
gerektirmez. Bir konsol penceresinde pencereye tıklamak (varsayılan olarak açık QuickEdit
modu) ya da *Düzenle → İşaretle* (*Edit → Mark*), siz Esc ya da Enter'a basana kadar
pencerenin çıktısını duraklatır; ser2netweb bu sırada iletmeye devam eder, yalnızca konsol
satırları bekler (bir sınırdan sonra düşürülür ve sayılır, sonraki satır kaç tane olduğunu
söyler); veri klasöründeki `all.log` her satırı içerir.

## Kurulum

Yönetici olarak açılmış (**Yönetici olarak çalıştır**) bir Komut İstemi'nden ya da
PowerShell'den:

```bat
ser2netweb-windows-x64.exe --install-service
```

Servis açılışta LocalSystem olarak başlar, bir hatadan 5 sn sonra yeniden başlar ve konsol
yönetim arayüzünün adresini bir kez sorar. Ardından yazılan URL'yi açın ve admin parolasını
belirleyin.

Servisi `sc stop ser2netweb` / `sc start ser2netweb` ile ya da *Hizmetler*'den
(`services.msc`; orada *ser2netweb* olarak listelenir) yönetin. Birden çok kurulumu
`--service-name NAME` ile yan yana çalıştırın: standalone exe'den adlandırılmış bir servis
`C:\Program Files\ser2netweb\NAME.exe`'yi ve `C:\ProgramData\ser2netweb\NAME`'i kendiliğinden
alır (bir kaynak checkout'undan her birine kendi `--data-dir`'ini verin). Varsayılan servisin
kendi klasörlerinden birinin adı (`can`, `logs`, `traces`, ...), bir `--data-dir`
vermedikçe reddedilir. `--data-dir` de ser2netweb'e ait bir klasör olmalıdır: içinde başka
dosyalar olan bir klasör reddedilir, çünkü içindeki her şey yalnızca SYSTEM ve
Administrators'a açık hale getirilir. Bir servisi `--uninstall-service` ile kaldırın (veri
klasörü kalır: son satır onu ve içindeki başka servislerin verisini yazar; ser2netweb
çalıştırmayan bir servise dokunulmaz; bir ser2netweb servisi yoksa 2.x'in
`ser2net` servisini kaldırır):

```bat
ser2netweb-windows-x64.exe --uninstall-service
```

### Servis başlamazsa

Servis, eşlemeleri başlatılıp yönetim arayüzü dinlemeye başlayana kadar *Başlatılıyor*,
ondan sonra *Çalışıyor* durumundadır; bu yüzden `--install-service` bunu bekler ve başlarken
duran bir servisi başarılı saymak yerine bildirir (çıkış koduyla ve nereye bakılacağıyla).
Event loop'u 90 sn takılı kalan bir servis `hang.log` yazar ve çıkar, 5 sn sonra yeniden
başlatılır (sınırı bir sistem ortam değişkeni olan `SER2NETWEB_LOOP_WATCHDOG` ayarlar,
en az 10; `0` = kapalı).

Veri klasörüne bakın (varsayılan olarak `C:\ProgramData\ser2netweb\`):

- `all.log` — ser2netweb'in log'u, açılışın neden başarısız olduğuyla birlikte (okunamayan
  bir `config.json`, kullanımda olan ya da bu makinede bulunmayan bir yönetim arayüzü adresi,
  yüklenemeyen bir TLS dosyası).
- `service.log` — Python'un kendisinin bildirdikleri (hiçbir işleyicinin yakalamadığı bir
  traceback, bir çökme dökümü); her açılışta baştan başlar, önceki açılışınki
  `service.log.1`'dir.
- *Olay Görüntüleyicisi → Windows Günlükleri → Uygulama* (*Event Viewer → Windows Logs →
  Application*), kaynak `ser2netweb` (servisin adı; 2.x'in servisi için `ser2net`): servis
  bir hatayla durduğunda nedeniyle birlikte bir hata kaydı. (Kaynak kayıtlı değildir; bu
  yüzden Olay Görüntüleyicisi önce olay 1 için bir açıklama bulamadığını söyler; neden
  ardından gelir.)

### Servisi yükseltme

Yeni `ser2netweb-windows-x64.exe`'yi indirin ve yönetici olarak açılmış bir komut isteminden
`--install-service`'i yeniden çalıştırın (aynı `--service-name` ile):

```bat
ser2netweb-windows-x64.exe --install-service
```

Servisi durdurur, `C:\Program Files\ser2netweb\` içindeki kopyayı değiştirir ve servisi yeniden
başlatır — **yerinde**, servisin adını ve kullandığı veri klasörünü koruyarak (servisin
kaydından okunur; bu yüzden `--data-dir` vermeyin). Yeni sürüm başlamazsa öncekisi geri
konur ve yeniden başlatılır. Servisin durması için 3 dakikaya, yeni sürümün başlaması için 5
dakikaya kadar beklenir.

Başka hesaplar o veri klasörünün üstündeki bir klasörün adını değiştirebiliyorsa (`C:\`
kökünde oluşturulmuş bir klasörde olduğu gibi) yükseltme uyarır: o klasörü kendilerine ait
biriyle değiştirebilirler. Veri klasörünü `C:\ProgramData\ser2netweb`'e taşıyın:
`sc stop ser2netweb`, klasörü oraya kopyalayın, sonra
`--install-service --data-dir C:\ProgramData\ser2netweb`; servis çalışana kadar eski klasörü
silmeyin. (Şu anki klasörde bir `config.json` varken `config.json`'u olmayan bir klasörü
gösteren `--data-dir` reddedilir; böylece bir yükseltme boş bir klasörle baştan başlayamaz.)

### 2.x'ten yükseltme (ser2net adlı servis)

2.9.x'e kadar servis `ser2net`, exe `C:\Program Files\ser2net\ser2net.exe`, veri de
`C:\ProgramData\ser2net\` idi. Yeni exe'yi indirin ve aynı komutu yönetici olarak açılmış bir
komut isteminden, `--service-name` ya da `--data-dir` vermeden çalıştırın:

```bat
ser2netweb-windows-x64.exe --install-service
```

- `ser2net` servisini bulur ve onu ser2net'in kurduğunu denetler (kayıtlı komut satırından:
  bir `ser2net*.exe` ya da `ser2net.py`'nin çalıştırdığı
  `--service --service-name ser2net --data-dir …`). Başka bir programın `ser2net` servisine
  dokunulmaz.
- Onu durdurur, yeni exe'yi `C:\Program Files\ser2netweb\`'e koyar, `ser2netweb` servisini
  kurup başlatır ve o çalışınca `ser2net` servisini ve `C:\Program Files\ser2net\` içindeki
  exe kopyasını siler. Yeni servis başlamazsa her şey geri konur ve `ser2net` servisi
  yeniden başlar.
- **Veri:** `C:\ProgramData\ser2netweb\` henüz yoksa `C:\ProgramData\ser2net\` oraya taşınır
  (tek bir yeniden adlandırma; yalnızca yöneticilere açık izinler de birlikte gider). Başka
  herhangi bir yerdeki veri klasörü (bir 2.8.0 kurulumunun `C:\ser2net\data`'sı, sizin
  verdiğiniz bir `--data-dir`) olduğu yerde kalır; adlandırılmış bir servisin klasörünü de
  (`C:\ProgramData\ser2net\NAME`) içerdiği sürece `C:\ProgramData\ser2net\` de öyle. Böyle
  bir servisi yükseltmek (sonraki madde) `C:\ProgramData\ser2netweb\`'i oluşturur; bu yüzden
  onun yanında varsayılan servisin verisi hangi sırayla olursa olsun eski klasörde kalır:
  hiçbir şey kaybolmaz, yeni servis onu orada kullanır.
- **Adlandırılmış servisler** (`--service-name NAME`, Hizmetler listesinde *ser2net (NAME)*)
  adlarını korur: her biri için `--install-service --service-name NAME` çalıştırın. Her biri
  yerinde yükseltilir: `C:\Program Files\ser2netweb\NAME.exe`'ye ve verisi
  `C:\ProgramData\ser2net\NAME` içindeyse `C:\ProgramData\ser2netweb\NAME`'e.
- **Windows Güvenlik Duvarı:** bir kural programı yoluyla belirtir ve program taşındı.
  `--install-service`'in yazdığı kuralı ekleyin (aşağıda) ve eskisini silin:
  `netsh advfirewall firewall delete rule name="ser2net"` (adlandırılmış bir servisinki:
  `name="ser2net (NAME)"`).
- Eski servis adını kullanan script'ler ve araçlar (`sc stop ser2net`, izleme) yeni adı
  kullanmalıdır. Bunun yerine eski adı korumak için `--service-name ser2net` ile kurun: bu,
  `ser2net` servisini adlandırılmış bir servis gibi yerinde yükseltir (exe'si ve verisi o
  zaman `C:\Program Files\ser2netweb\ser2net.exe` ve `C:\ProgramData\ser2netweb\ser2net`'e
  taşınır).

### Kaynak checkout'undan kurulum

Bir kaynak checkout'u kendini yalnızca yöneticilere açık bir klasöre kopyalayamaz; bu yüzden
SYSTEM ve Administrators dışında bir hesap yorumlayıcıyı, checkout'u, `ser2netweb\`'i ya da
`lib\`'i değiştirebildiği sürece `--install-service` reddeder — klasörün sahibiyse sizin
kendi hesabınız da dahil. Checkout'u ve Python'u Administrators'a ait `C:\Program Files\`
(ya da yalnızca yöneticilere açık başka bir klasör) altına koyun; zaten var olan bir klasör
için yönetici olarak açılmış bir komut isteminden:

```bat
icacls "C:\Program Files\ser2netweb-src" /setowner *S-1-5-32-544 /t /c
icacls "C:\Program Files\ser2netweb-src" /reset /t /c
```

Konuma olduğu gibi güveniyorsanız `--allow-unsafe-location` ekleyin; servis o zaman her
açılışta log'a bir uyarı yazar.

## Windows Güvenlik Duvarı

Bir LocalSystem servisi etkileşimli "bu uygulamaya izin ver" sorusunu hiçbir zaman almaz;
bu yüzden siz bir kural ekleyene kadar güvenlik duvarı **diğer host'ların** yönetim arayüzüne
(bir LAN adresine bağlıysa), seri eşleme portlarına (varsayılan olarak `0.0.0.0`'da
dinlerler) ve cluster'ın UDP keşif portuna (41750) ulaşmasını engeller. Aynı makineden yerel
erişim çalışmaya devam eder; bu yüzden durum ilk başta göze çarpmaz.

Loopback dışında dinleyen bir şey varsa `--install-service` tam komutu yazar. Programa bağlı
tek bir kural yönetim arayüzünü, bütün eşleme, havuz ve CAN servisi portlarını ve cluster'ı
kapsar:

```bat
netsh advfirewall firewall add rule name="ser2netweb" dir=in action=allow program="C:\Program Files\ser2netweb\ser2netweb.exe" enable=yes
```

Kaldırmak için:

```bat
netsh advfirewall firewall delete rule name="ser2netweb"
```

Adlandırılmış bir servis (`--service-name NAME`) kendi exe'si
`C:\Program Files\ser2netweb\NAME.exe` için ayrı bir kural gerektirir; `--install-service`
onu kullandığı kural adıyla (`ser2netweb (NAME)`) yazar.

İki ortam değişkeni ser2netweb'in Windows'u nasıl kullandığını değiştirir (servis için: sistem
ortam değişkenleri, ardından servisi yeniden başlatın): `SER2NETWEB_WINDOWS_LOOP=proactor`
varsayılan event loop'un 512 soket sınırını kaldırır, `SER2NETWEB_WINDOWS_SERIAL=pyserial` de
bir sanal COM sürücüsü hız denetimli yazmalarla sorun çıkarırsa pyserial'ın kendi seri yazma
biçimine döner (rehberin [*Servis olarak çalıştırma*](kilavuz/service.md) sayfası).

ser2netweb güvenlik duvarını sizin için açmaz (varsayılan olarak güvenli). Yönetim arayüzüne
LAN'da gerek yoksa onu `127.0.0.1`'e bağlayıp SSH / bir reverse proxy üzerinden ulaşmayı
tercih edin; eşleme portlarına diğer host'lardan ulaşmak için kural yine gerekir. Bir reverse
proxy (IIS ARR, nginx) arkasında **Ayarlar → Reverse proxy**'yi ayarlayın — servis bunun için
ortam değişkeni gerektirmez ([REVERSE-PROXY.md](REVERSE-PROXY.md)).

## CAN hatları

Windows'ta bir CAN hattı adaptörünü exe'nin içinde gelen python-can üzerinden kullanır
(winget, Scoop ve Chocolatey'den kurulunca da; bir pip kurulumu `ser2netweb[can]` gerektirir).
Bir Kvaser adaptörü (bir Leaf v3) için **Kvaser Drivers for Windows**'u (CANlib) kurun;
hattın formu o zaman CANlib kanallarını seri numaralarıyla listeler. Adaptörü seri
numarasıyla seçin: yeniden takıldığında kanal numaraları değişebilir.

CANlib bir kanalın bit hızını ve modlarını onu ilk açan programa bırakır: kanalda zaten
CanKing ya da başka bir CANlib aracı varsa hat, ayarlarının uygulanmadığını söyler. Diğer
programı kapatın: hat kanalı yaklaşık 5 sn içinde kendi ayarlarıyla kendiliğinden kurar. Ya da
orada aynı bit hızını ayarlayın veya ser2netweb'i önce başlatın.

Bir hattın ağ servisleri eşleme portları gibi dinler ve aynı güvenlik duvarı kuralını
gerektirir ([Windows Güvenlik Duvarı](#windows-güvenlik-duvarı)). Adaptörü USB/IP üzerinden
ödünç vermek bir Linux sunucu gerektirir; Windows'ta onu
[usbipd-win](https://github.com/dorssel/usbipd-win) ile elle paylaşın. Windows'taki bir
geliştirici PC'si bir hatta `ser2netweb-can` istemcisiyle ulaşır (CanKing için Kvaser sanal
kanalı olarak hat, python-can arayüzü) ve ödünç verilen bir adaptörü usbip-win2 ile ödünç
alır. Diğer her şey:
[`CAN.md`](CAN.md).

## Yönetim arayüzünün adresini değiştirme

Yönetici olarak açılmış bir komut isteminden (bir `--service-name` verdiyseniz aynısıyla):

```bat
ser2netweb-windows-x64.exe --install-service --reconfigure
```

Servisi durdurur, adresi konsolda sorar, kaydeder ve servisi onunla yeniden başlatır. (Servis
çalışırken `--reconfigure`'ü tek başına çalıştırmak reddedilir: veri klasörü aynı anda
yalnızca bir çalışan kuruluma izin verir.)

Servis açılışta ağı beklemeden başlar. Yönetim arayüzünün (ya da bir eşlemenin) adresi o anda
henüz kullanılamıyorsa (DHCP'nin henüz atamadığı bir LAN IP'si, takılı olmayan bir kablo,
hâlâ başka bir programın tuttuğu bir port) servis çalışmayı sürdürür: eşlemeler başlar,
yönetim arayüzü ve böyle her eşleme de dinleyebilene kadar en fazla 30 sn arayla kendi
kendine yeniden dener (`all.log` bunu bir kez, ayağa kalktıklarında da bir kez daha yazar).

## Servis çalışırken config.json'u değiştirme

`config.json`'u (elle ya da bir dağıtım aracıyla) düzenledikten sonra çalışan servise onu
yeniden okutun — yeniden başlatma yok, ayarları değişmeyen eşlemeler istemcilerini korur:

```bat
"C:\Program Files\ser2netweb\ser2netweb.exe" --reload --data-dir C:\ProgramData\ser2netweb
```

(ya da Ayarlar → *Yapılandırma yedekleri* → *config.json'u yeniden yükle*). Doğrulanmayan bir
dosya hiçbir şeyi değiştirmez; nedenini `all.log` yazar. Aynı yollardaki yenilenmiş bir
yönetim arayüzü sertifikası da yeniden yüklemeyle okunur. Yönetim arayüzünün yeni bir adresi
yukarıdaki yeniden kurulumu gerektirir.

## Veri klasörü başına tek kurulum

ser2netweb çalışırken veri klasörünü kilitler (`ser2net.lock`); böylece iki süreç birbirinin
`config.json`'unun üzerine yazmasın diye **aynı** veri klasöründeki ikinci bir kurulum
başlamayı reddeder — servis çalışırken düz bir `--reconfigure` de.
`--set-password`, `--sign-out-all` (hesap kurtarma) ve `--reload` reddedilmez: servis
çalışırken isteği ona iletirler, o da hemen uygular; servis durmuşken `--reload`'un
yapacağı bir şey yoktur, diğer ikisi ise
kilidi `config.json`'u değiştirdikleri an için alır ve bu sırada başlayan bir servis onları
bekler.
`--install-service` kilidi yalnızca yükselttiği servisi durdurduktan sonra denetler. Gerçekten
ayrı bir kurulum çalıştırmak için ona kendi `--data-dir`'ini (ve `--service-name`'ini) verin.

## İmzasız derlemeler ve SmartScreen

Sürümler **henüz kod imzalı değil**; bu yüzden exe'yi ilk çalıştırdığınızda SmartScreen
uyarabilir ("Windows bilgisayarınızı korudu"), bazı antivirüs ürünleri de onu daha kolay
işaretler. Güvenmeden önce indirdiğiniz dosyayı doğrulayın:

- **Sağlama toplamı** (PowerShell) — sürüme eklenmiş `SHA256SUMS` dosyasıyla karşılaştırın:
  ```powershell
  Get-FileHash .\ser2netweb-windows-x64.exe -Algorithm SHA256
  ```
  (Windows'ta varsayılan olarak `sha256sum` yoktur; `Get-FileHash` kullanın.)
- **Derleme kaynağı imzası (build provenance)** (GitHub CLI gerekir) — dosyayı GitHub
  Actions'ın bu depodan derlediğini kanıtlar:
  ```powershell
  gh attestation verify .\ser2netweb-windows-x64.exe -R haliskilic/ser2netweb
  ```

Doğruladıktan sonra SmartScreen'i **Ek bilgi → Yine de çalıştır** ile geçin. İmzalama, bir
imzalama servisi kurulduğunda eklenecek (bkz. [`SIGNING.md`](maintainers/SIGNING.md)); bu
bölüm o zaman kısalacak.
