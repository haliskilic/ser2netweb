---
title: "Güncellemeler: sürüm denetimi, tek tık kurulum"
description: "ser2netweb yeni sürümlere bakar, admin'lerine bildirir ve kurabildiği yerde tek tıkla, GitHub'a karşı doğrulayarak kurar; küme düğümleri ve Linux binary'si."
---

**🌐 [Türkçe](updates.md) · [English](../../user-guide/updates.md)**

# Güncellemeler

ser2netweb'in yeni bir sürümü nasıl bulduğu, admin'lerine nasıl bildirdiği ve nasıl kurduğu. [Otomatik kurulumlar, güncelleme halkaları ve filo güncellemeleri](fleet-updates.md) ayrı bir sayfadadır.

ser2netweb yeni bir sürüm çıkıp çıkmadığına kendisi bakar (Ayarlar → *Güncellemeler*;
`config.json`'da `updates`) ve admin'lerine haber verir: panoda sürümü, sürüm notlarının
bağlantısını ve, bu kopya sürümü kendi kendine kurabiliyorsa **Kur** düğmesini, kuramıyorsa bu
tür kurulumun nasıl güncelleneceğini gösteren bir şerit; aynısı Ayarlar → *Güncellemeler*'de
ve `GET /api/v1/updates`'te, isteğe bağlı *Yeni ser2netweb sürümü* (`update_available`)
bildirimi olarak da her sürüm için bir kez. Bir admin tıklamadan ya da komut vermeden hiçbir
şey kurulmaz; *Bildir* modunda o zamana kadar hiçbir şey indirilmez de (aşağıda: *Bir sürümü
kurmak*); bir yama sürümünü kendiliğinden, bakım penceresinde kuran yalnızca *Otomatik*
moddur (bkz. [*Otomatik kurulumlar*](fleet-updates.md#otomatik-kurulumlar)). Daha yeni bir sürümün ilk açılışı isteğe bağlı
*ser2netweb güncellendi* (`update_installed`) bildirimini gönderir.

**Ne zaman, ne.** Varsayılan mod *Bildir*, açılıştan 15 ila 45 dakika sonra, sonra her 24
saatte bir kontrol eder (*Kontrol aralığı*, 1–168 saat; üstüne rastgele en çok bir saat,
böylece birçok düğüm aynı anda sormaz); bu, yeniden başlatmalardan sonra da sürer (sonraki
zaman `update-state.json`'da tutulur). *Şimdi kontrol et* (Ayarlar, admin token'ıyla
`POST /api/v1/updates`, en çok dakikada bir) hemen kontrol eder; `ser2netweb --check-update`
komut satırından kontrol eder (çıkış 0: güncel, 2: daha yeni bir sürüm var, 1: kontrol
başarısız ya da sürüm reddedildi), mod *Kapalı* iken ve ser2netweb çalışırken de. Bir kontrol
GitHub'ın API'sine en son sürümü `User-Agent: ser2netweb` ve önceki yanıtın ETag'iyle sorar,
bu kurulum hakkında hiçbir şey göndermez; GitHub'ın adres başına saatte 60 API isteği sınırına
uyulur (sınıra takılan bir kontrol GitHub'ın verdiği zamana kadar bekler). Bulunan bir sürüm,
sonraki bir kontrol onun kaynağına ulaşamasa da önerilmeye devam eder. Kaynaklar ya da
GitHub'la karşılaştırma değiştirilince önceki ayarlarla bulunan ve indirilen artık önerilmez,
kurulmaz; kaynaklara birkaç saniye içinde yeniden sorulur. Tam olarak neyin gönderildiği: [PRIVACY.md](../PRIVACY.md#host-dışına-neler-çıkar). *Kapalı*
(`"updates": {"mode": "off"}`): hiçbir şey kontrol edilmez, gönderilmez, dosya yazılmaz.
Hiçbir zaman önerilmez: bir ön sürüm, daha yeni olmayan bir sürüm.

**Gerçekten o sürüm mü?** ser2netweb'in kendine ait bir imza anahtarı yoktur; bir sürüme GitHub
üzerinden güvenilir. Her sürümde `update-manifest.json` vardır (kurulabilir her dosyanın adı,
boyutu ve SHA-256'sı); sürümün `SHA256SUMS`'u ve GitHub API'sinin her dosya için gösterdiği
SHA-256 ile tutmalı, ayrıca GitHub'da manifestoyu o etiket için `release.yml`'nin derlediğine
dair bir onay (attestation) bulunmalıdır (`gh attestation verify update-manifest.json -R
haliskilic/ser2netweb` aynısını imzalarıyla birlikte kontrol eder). Dosyaları tutmayan bir sürüm
*reddedilir*: öyle gösterilir, uyarı olarak loglanır, hiçbir zaman önerilmez. Onayı olmayan ya
da başka bir iş akışını gösteren bir sürüm *doğrulanamadı* olarak gösterilir (nedeniyle);
GitHub'ın API'sine sorulamazsa kontrol bunu söyler ve devam eder. Yama / ara / büyük sürüm
ayrımı sürüm numarasından gelir (3.2.0 → 3.2.1 yama, → 3.3.0 ara, → 4.0.0 büyük sürüm).

**Kaynaklar** (*Kaynaklar*, satır başına bir tane, bu sırayla sorulur; ilk yanıt veren
geçerlidir):
- `github` — GitHub'daki sürümler (varsayılan);
- `folder <yol>` — bir sürümü tutan klasör: internet erişimi olmayan makineler için bir ağ
  paylaşımı (`\\sunucu\paylasim\ser2netweb`, `/mnt/share/ser2netweb`). İnterneti olan bir
  makinede `ser2netweb --make-update-mirror KLASÖR` ile doldurun (en son sürüm ya da
  `--version X`): manifestoyu, `SHA256SUMS`'u ve kurulabilir her dosyayı indirir; manifestoyu
  ikisiyle ve her dosyanın GitHub onayıyla, her dosyanın boyutunu ve SHA-256'sını kontrol eder;
  zaten orada olanı korur ve yerini aldığı sürümün dosyalarını kaldırır (klasördeki başka
  hiçbir şeyi değil). Yeni dosyalar adlarını ancak hepsi indikten sonra alır (o zamana kadar
  `<ad>.new`), manifesto en son yazılır: klasör dolarken, iş yarıda kesilse bile, önceki sürüm
  olarak kalır; sonraki çalıştırma kaldığı yerden sürer. Sonraki sürüm için yeniden çalıştırın
  (zamanlanmış bir görev ya da cron);
- `url <adres>` — aynı dosyalar bir web sunucusunda (`https://mirror.lan/ser2netweb/`);
- `peer <düğüm>` — LAN cluster'ın doğruladığı bir sürümü aktaran başka bir düğümü (kimliği
  ya da adı; aşağıda *Başka bir küme düğümünden*).

Bir klasörün ya da web sunucusunun dosyaları, *Bir klasörün ya da web sunucusunun dosyalarını
GitHub'daki sürümle karşılaştır* işaretliyken (varsayılan) GitHub'daki aynı sürümün
manifestosuyla karşılaştırılır: farklıysa reddedilir, GitHub'a ulaşılamazsa *doğrulanamadı*
olarak kalır (bir admin karar verir). İnternet erişimi olmayan bir ağda işareti kaldırın:
klasöre o zaman ayarlandığı gibi güvenilir ve GitHub'a hiçbir şey gönderilmez. *Bakım
penceresi* (günler, başlangıç, süre), *Otomatik* modun bir sürümü kurduğu zamandır (bkz.
[*Otomatik kurulumlar*](fleet-updates.md#otomatik-kurulumlar)).

**Başka bir küme düğümünden.** Bir LAN cluster'da (Ayarlar → *LAN cluster*, her düğümde aynı
anahtar), *Mod*'u *İndir* ya da *Otomatik* olan ve GitHub'a, bir klasöre ya da bir web sunucusuna ulaşan bir
düğüm, doğruladığını diğer düğümlere aktarır; böylece internet erişimi olmayan ya da her biri
GitHub'a gitmemesi gereken makineler ondan güncellenir. Kontrolü bir sürüm bulunca, eşlerinin
ihtiyaç duyduğu dosyaları da indirir — her düğüm, kurulumunun bir sürümün hangi dosyasını
aldığını ve güncellemeyi kendisi kurup kurmadığını cluster'a söyler —, her birini sürümün
manifestosuyla karşılaştırır (GitHub'dan, kendi dosyası gibi onayıyla) ve veri klasöründe
`updates/relay/<sürüm>/` içinde saklar: yalnızca en yeni sürüm, en çok 1 GiB; daha yeni bir
sürüm geldiğinde, mod artık *İndir* ya da *Otomatik* olmadığında ya da cluster kapandığında silinir. Diğer
düğümlere `peer <düğüm>` kaynağını verin (aktaran düğümün Ayarlar → *LAN cluster*'da görünen
kimliği ya da adı). Onların kontrolü o düğüme sürümün manifestosunu ve `SHA256SUMS`'unu sorar;
dosya ondan indirilir ve yalnızca manifestodaki boyut ve SHA-256 ile tutarsa saklanır. GitHub'a
ulaşılabildiği ve karşılaştırma işaretli olduğu sürece manifesto, bir klasördeki gibi,
GitHub'ınkiyle aynı olmalıdır. GitHub'a ulaşılamadığında sürüme aktaran düğüm kefil olur — onu
onaylarıyla GitHub'dan almış ya da bir klasörünkini GitHub'ınkiyle karşılaştırmıştır — ve sürüm
doğrulanmış sayılır; karşılaştırmamış bir düğüm (karşılaştırması kapalı bir klasör) onu
*doğrulanamadı* olarak bırakır, bir admin'in onayına. Yalnızca cluster anahtarı olan düğümler
sorabilir (istekleri ve yanıtlar onunla imzalanır); bir oturum ya da API token'ı hiçbir şey
alamaz. Aktaran düğüm dosyasını edinmeden soran bir düğüme bu söylenir; aktaran düğüm dosyayı o
zaman indirir ve soran düğüm beş dakika sonra yeniden kontrol eder (en çok altı kez, sonra
*Kontrol aralığı*na göre). Kendisi güncel olduğu için aktaracak bir şeyi olmayan bir düğüm de
yanıt vermiş sayılır: başka bir kaynağında daha yeni bir sürüm yoksa soran düğüm de günceldir.
**systemd altındaki Linux
ikili dosyası** başka bir düğümden gelen sürümü sözüne güvenerek almaz: root'un kurulum
programı onu ancak güvendiği kaynaklardan birinde (`/etc/ser2netweb/update-trust.json` başka
kaynak saymıyorsa GitHub) aynı sürüm varsa kurar ve düğümden gelen dosyayı o kaynağın
manifestosuyla karşılaştırır; Ayarlar → *Güncellemeler* bunu söyler.

**Bir sürümü kurmak.** Kurulum kendi programını değiştirebiliyorsa, kontrolün bulduğu sürümü
bir admin tek tıkla kurar: panodaki şeritte ya da Ayarlar → *Güncellemeler*'de *X.Y.Z sürümünü
kur…*, admin token'ıyla `POST /api/v1/updates/install` ya da komut satırında
`ser2netweb --update`.

| Kurulum | Sürümü ne kurar | Yeniden başlatma |
|---|---|---|
| Windows servisi (exe'den `--install-service`) | servisin kurulum programı olarak yeni exe: servisi durdurur, exe'yi değiştirir ve servisi başlatır | kendiliğinden; yeni sürüm önceki gibi çalışmazsa önceki exe geri gelir |
| `ser2netweb-install.sh` ile kurulan Linux binary'si | root'un güncelleme unit'i; sürümü root'un güvendiği kaynaklardan bir kez daha doğrular | kendiliğinden; yeni sürüm önceki gibi çalışmazsa önceki binary geri gelir |
| Elle çalıştırılan Windows exe'si ya da Linux binary'si | program dosyası yerinde değiştirilir (önceki `<ad>.previous` olarak kalır) | ser2netweb'i siz yeniden başlatırsınız |
| pip / pipx (sanal ortam ya da kullanıcının kendi paketleri) | ser2netweb'i çalıştıran Python ile `python -m pip install --upgrade <doğrulanmış wheel>`; pip değişen bağımlılıkları ayarlı olduğu dizinden alır | ser2netweb'i siz yeniden başlatırsınız; yeni sürüm önceki gibi çalışmazsa önceki sürüm yeniden kurulur (bir sonraki yeniden başlatmadan itibaren o çalışır) |
| diğer her şey (`.deb` / `.rpm`, AUR, winget, Scoop, Chocolatey, Homebrew, snap, Docker, bir dağıtımın paketi, kaynak kod kopyası) | ser2netweb değil: kendi aracı, şeridin gösterdiği komutla (aşağıda *Elle güncelleme*) | |

İlk dördünden biri bunu o an yapamıyorsa (pip yok, sistemin yönettiği bir Python ya da
`--target` klasörü, hesabın yazamadığı bir program klasörü, güncelleme unit'leri kurulu
değil) sayfa nedenini söyler ve onun yerine komutu gösterir. Tıklamadan sonra olanlar:

1. **Önceki adım.** Sayfa bir kurulumun neleri yarıda keseceğini listeler: USB/IP üzerinden
   ödünç verilmiş bir CAN hattı adaptörü, süren bir yakalama, oynatma, test işi ya da zaman
   çizelgesi kaydı, bir eşlemenin süreli kaydı, bir konsol dizisi ya da dosya aktarımı
   (yalnızca tekrarlanan bir komut değil), bir önyükleyici işi, onay bekleyen yüklenmiş bir eşleme içe
   aktarması, varsayılan olarak kaydedilmemiş canlı değişiklikler (yeniden başlatma onları
   düşürür). Ancak *Yine de kur* (`"force": true`) ile devam eder. Kaç istemcinin
   bağlantısının kesileceğini de söyler.
2. **İndirme ve doğrulama.** Sürümün bu kuruluma ait dosyası veri klasöründe
   `updates/staged/<sürüm>/` içine konur (*İndir* modunda zaten oradadır): geçici bir adla
   yazılır ve ancak manifestodaki boyut ve SHA-256 ile tutarsa saklanır. Kaynaklar o anda
   yeniden sorulur; yani kurulan, kaynakların o an sunduğu sürümdür. GitHub'dan kurulumda
   hem manifestonun *hem de* o dosyanın onayı (attestation) şarttır: eksik olan ya da başka
   bir iş akışını veya etiketi gösteren bir onay sürümü reddettirir; sorulamayan bir API
   (ulaşılamıyor, istek sınırı) "sonra yeniden dene" demektir, asla "sorun yok" değil.
   GitHub ile karşılaştırılamayan (*doğrulanamadı*) bir klasör, web sunucusu ya da küme
   düğümü sürümü,
   ancak bir admin o sürüm için onay kutusunu işaretledikten sonra kurulur
   (`"approve_unverified": true`); kimin onayladığı `staged.json`'da ve denetim kaydında
   (`update_approve`) saklanır.
3. **Devir.** `config.json` `backups/` içine alınır, çalışan eşlemeler ve açık CAN hatları
   not edilir, denetim kaydına `update_install` yazılır (kim, hangi sürümden hangisine) ve
   kurulum programı işi devralır. Aynı anda tek güncelleme yapılır.
4. **Yeni sürüm kendini kontrol eder.** İlk açılışında, önceden çalışan eşlemeler ve CAN
   hatları yeniden çalışana ve yönetim arayüzü dinlemeye başlayana kadar en çok 90 saniye
   bekler ve bunu bildirir. Bir servisin kurulum programı bu bildirimi 120 saniye bekler:
   gelmezse ya da "önceki gibi değil" derse önceki sürümü geri koyar ve başlatır (*geri
   alındı*); bir pip / pipx kurulumunun yeni sürümü önceki sürümü kendisi yeniden kurar
   (aşağıda *pip / pipx: geri dönüş yolu*). Kurulum sürerken kendini yenileyen sayfa sonunda
   *X.Y.Z sürümüne güncellendi* ya da neden olmadığını gösterir; pano da bir gün boyunca
   gösterir. Bildirimler *ser2netweb
   güncellendi* (`update_installed`) ve *Güncelleme başarısız* (`update_failed`, nedeniyle);
   denetim kaydında `update_installed` ya da `update_failed` bulunur.

Hiçbir zaman kurulmaz: çalışan sürüm ya da daha eskisi, bir ön sürüm, dosyaları tutmayan bir
sürüm, kontrolün önerdiğinden başka bir sürüm, bu sürümden kendi kendine güncellenmediğini
söyleyen bir sürüm. Kurulumu başarısız olan bir sürüm kendiliğinden yeniden indirilmez; bir
admin yeniden deneyebilir, sonraki sürüm ise her sürüm gibi ele alınır.

**Modlar.** *Bildir* (varsayılan): kontrol eder ve haber verir; sürüm, bir admin kurduğunda
indirilir. *İndir*: kurulum onu kurabiliyorsa sürümü bulunur bulunmaz indirir ve doğrular;
böylece sonradan kurmak bir an sürer ve ağ gerektirmez. *Otomatik*: *İndir* gibi, ayrıca bu
düğümün kendisinin doğruladığı bir yama sürümünü bakım penceresinde kendiliğinden kurar; ara
ya da büyük bir sürüm bir adminin onayını bekler (bkz. [*Otomatik kurulumlar*](fleet-updates.md#otomatik-kurulumlar)). *Kapalı*:
hiçbir şey.

**REST.** `GET /api/v1/updates` yanıtında `install` vardır: `available` (ve neden olmadığı:
`why`), `kind`, `restarts`, `state` (`idle`, `downloading`, `staged`, `installing`,
`waiting-restart`, `installed`, `failed`, `rolled-back`) ile onun `version`, `detail` ve
`progress` alanları, `staged` (indirilmiş sürüm) ve `last` (son kurulum). Bu yanıtı her
token okuyabildiği için içinde klasör, adres ya da başka bir yol bulunmaz: yerlerinde `…`
durur (ayrıntılar Ayarlar → *Güncellemeler*'de ve `all.log`'da; yalnızca elle nasıl
güncelleneceğini söyleyen `how`'un komutları bir admin token'ına ve bir Filo kapsamı olan
token'a bütün olarak verilir). Admin token'ıyla
`POST /api/v1/updates/install` `{"version": "X.Y.Z"}` (ayrıca `"force"`,
`"approve_unverified"` ve 3.12.1'den beri `"drop_live"`: varsayılan olarak kaydedilmemiş
canlı değişiklikler onu bekletmez) kurulum başlayınca 202, aksi halde 409 döner: `busy` (bir kurulum
sürüyor, ya da `busy` neyi yarıda keseceğini listeler), `not_found` (önerilen sürüm bu
değil), `not_installable` (nedeni `detail`'de), `approval_needed`, `updates_off`. REST API'de
1.6.0'dan beri vardır (özellikler `update-install` ve `update-auto`; `install.auto` ve
`POST /api/v1/updates/approve`: [*Otomatik kurulumlar*](fleet-updates.md#otomatik-kurulumlar)).

**Komut satırı.** `ser2netweb --update` aynı kurallarla kontrol eder, indirir, doğrular ve
kurar; mod *Kapalı* iken ve ser2netweb çalışırken de. Kurmadan önce sorar (`--yes`: sormadan);
`--version X.Y.Z` yalnızca o sürümü kurar; `--from KLASÖR` sürümü, `config.json`'daki kaynaklar
ne olursa olsun, bir klasörden alır (USB bellekteki bir ayna). Doğrulanamayan bir sürüm ancak
soruda sürüm numarası yazılırsa ya da `--yes --version X.Y.Z` ile kurulur. ser2netweb'i
yeniden başlatan bir kurulum programı beklenir ve sonucu yazılır; çıkış kodu 0: kuruldu ya da
daha yenisi yok, 1: kurulmadı. Komut nelerin çalıştığını bilmez: o veri klasörüyle çalışan
bir ser2netweb güncellemeyi birkaç saniye içinde kuruluyor olarak gösterir, hangi eşlemelerin
ve CAN bus'ların çalıştığını yeni sürümün kendi kontrolü için ona not eder ve nasıl bittiğini
bildirir; çalışan biri yoksa yeni sürümün kendi kontrolü, açılabilmesidir. Windows servisi
için servisin exe'sini yönetici
komut isteminden servisin veri klasörüyle (`--data-dir`) çalıştırın; `ser2netweb-install.sh`
ile kurulan Linux binary'sinde `sudo ser2netweb --update` sürümü root'un güncelleyicisine
verir.

**Elle güncelleme** (ser2netweb'in sürümü kendisinin kurmadığı yerde şeridin gösterdiği;
`ser2netweb --about` türünü söyler):

| Kurulum | Güncelleme |
|---|---|
| Elle çalıştırılan Windows exe'si | `ser2netweb-windows-x64.exe`'yi indir, `SHA256SUMS` ile karşılaştır, exe'yi değiştir |
| Windows servisi | yeni exe, yönetici komut isteminden: `ser2netweb-windows-x64.exe --install-service` (yerinde, veri kalır) |
| `ser2netweb-install.sh` ile kurulan Linux binary'si | yeni binary, unit, betik ve `SHA256SUMS` tek klasöre, sonra `sudo sh ser2netweb-install.sh` |
| Elle kurulan Linux binary'si | binary'yi değiştir, yeniden başlat |
| Depodan `.deb` / `.rpm` | `sudo apt update && sudo apt install --only-upgrade ser2netweb`, `sudo dnf upgrade ser2netweb`, `sudo zypper update ser2netweb` |
| Dosyasından `.deb` / `.rpm` | `sudo apt install ./ser2netweb_X.Y.Z_amd64.deb`, `sudo dnf install ./ser2netweb-X.Y.Z-1.x86_64.rpm` |
| AUR | `yay -Syu ser2netweb-bin`, sonra `sudo systemctl try-restart ser2netweb` |
| pip / pipx | `pipx upgrade ser2netweb` ya da `python -m pip install --upgrade ser2netweb`, sonra yeniden başlatma |
| Homebrew | `brew upgrade ser2netweb && brew services restart ser2netweb` |
| Snap | kendini günceller; hemen: `sudo snap refresh ser2netweb` |
| winget / Scoop / Chocolatey | `winget upgrade haliskilic.ser2netweb`, `scoop update ser2netweb`, `choco upgrade ser2netweb` (servis: `--install-service` yeniden) |
| bir dağıtımın paketi | dağıtımın paket yöneticisi (sürümü daha sonra gelebilir) |
| Docker | `docker compose pull && docker compose up -d` |
| kaynak kod kopyası | `git pull` (ya da yeni kaynak kodun üzerine açılması), sonra yeniden başlatma |

**Windows: exe güncellemeyi kendisi kurduğunda.** Bir servis çalıştırdığı exe'yi
değiştiremez; bu yüzden indirilen exe'yi kendi kurucusu olarak başlatır
(`<veri>\updates\staged\<sürüm>\ser2netweb-windows-x64.exe --apply-update`); bu süreç servis
durduğunda da çalışmayı sürdürür. Dosyayı sürümün manifestosu ve `SHA256SUMS` ile bir kez
daha karşılaştırır ve şunları reddeder: SYSTEM ve Administrators dışında bir hesabın
değiştirebildiği bir yer (veri klasörü, onun üstünde böyle bir hesabın yeniden
adlandırabildiği bir klasör, `%ProgramFiles%\ser2netweb`), kurulu olandan daha yeni olmayan
bir sürüm, bir güncelleme sürerken ikincisi. Sonra servisi durdurur, yeni exe'yi
`%ProgramFiles%\ser2netweb\ser2netweb.exe`'nin (adlandırılmış bir serviste `<ad>.exe`) yerine
koyar, servisi başlatır ve yeni sürümün eskisi gibi çalıştığını bildirmesini en çok iki dakika
bekler. Yeni sürüm başlamazsa, bir sorun bildirirse ya da hiçbir şey bildirmezse yerine
geçtiği exe geri konur ve yeniden başlatılır (*geri alındı*). Her adım
`<veri>\updates\update.log` dosyasındadır. Başarılı bir güncellemeden sonra yerine geçilen exe,
bir sonraki güncelleme başarılı olana kadar `ser2netweb.exe.previous` olarak kalır; ona elle
dönmek için yönetici komut isteminden:

```
sc stop ser2netweb
move /y "%ProgramFiles%\ser2netweb\ser2netweb.exe.previous" "%ProgramFiles%\ser2netweb\ser2netweb.exe"
sc start ser2netweb
```

(`move` komutunu `sc query ser2netweb` STOPPED dedikten sonra verin; eski bir sürümün daha
yeni bir `config.json` ile ne yaptığı:
[Yapılandırma & durum dosyaları](configuration.md) içinde *Eski bir sürüme
dönmek*). Elle çalıştırılan bir exe, klasörüne yazılabiliyorsa kendi dosyasını değiştirir:
çalışan exe `ser2netweb.exe.previous` olarak yeniden adlandırılır, yenisi onun adını alır ve
ser2netweb yeniden başlatılana kadar eski sürüm olarak çalışmayı sürdürür; geri dönmek için
onu durdurup iki dosyaya eski adlarını verin. Elle çalıştırılan Linux binary'si aynısını
`ser2netweb.previous` ile yapar. O dosyayı yeniden başlatana kadar yerinde bırakın (çalışan
program hâlâ ondan okur); başka bir sürüm ancak ondan sonra kurulur.

**Elle geri dönmek ve Otomatik mod.** Burada kurulmuş bir sürüm, yerinde daha eski bir sürüm
çalışıyorsa kendiliğinden yeniden kurulmaz: *Otomatik* mod bunu söyler ve bir adminin
*Kur*'unu ya da bir sonraki sürümü bekler.

**pip / pipx: geri dönüş yolu.** pip onu değiştirmeden önce çalışan sürüm, veri klasöründe
`updates/previous/` içinde bir wheel olarak saklanır; wheel, pip'in kurduğu haliyle sürümün
kendi dosyalarından yapılır (her biri pip'in onun için not ettiği SHA-256 ile karşılaştırılır;
bunun için hiçbir şey indirilmez). Bu klasör ve içindekiler hiçbir zaman bir bağlantı
üzerinden kullanılmaz, yalnızca hesabın kendisine aitse ve başka kimse yazamıyorsa
kullanılır; root olarak çalıştırılan `ser2netweb --update` bunları veri klasörünün sahibi
olarak yazar. pip'in kurduğu, sürüm de kopya da, dosyanın önce SHA-256'sı kontrol edilen özel
bir kopyasıdır. Yeni sürüm, güncellemeden sonraki açılışında önceki gibi
çalışmazsa (kendi kontrolü, yukarıda 4. adım) bu kopyayı yeniden kurar
(`python -m pip install --force-reinstall --no-deps --no-index`), bunu söyler (*geri alındı*,
`update_failed`) ve yeniden başlatılana kadar çalışmayı sürdürür: önceki sürüm bir sonraki
yeniden başlatmadan itibaren çalışır. Yeni sürümün her açılışı, yapılandırması okunur okunmaz,
eşlemeleri ve CAN hatları başlamadan sayılır; o kontrolü bitiremeyen (ilk 90 saniyesinde
durdurulan ya da çöken) iki açılıştan sonraki üçüncü açılış kopyayı orada, hiçbir şey
çalışmadan yeniden kurar ve yukarıdaki gibi sürer. Başarılı geçmiş bir kontrolü sayım asla
geri almaz. pip'in yeni sürüm için değiştirdiği bağımlılıklar olduğu gibi kalır. Kopya bir
sonraki güncellemeye kadar kalır; ona elle dönmek için ser2netweb durdurulmuşken:
`python -m pip install --force-reinstall --no-deps <veri klasörü>/updates/previous/ser2netweb-<sürüm>-py3-none-any.whl`.
Kopya yapılamıyorsa (paketin bir dosyası pip onu kurduktan sonra değiştirilmiş), güncelleme
bu geri dönüş yolu olmadan sürer ve log bunu pip çalışmadan önce söyler. Açılışı sayılmadan
önce (yapılandırmasını okurken ya da daha önce) başarısız olan ya da takılan yeni bir sürüm
kendiliğinden geri dönmez: o komutu kullanın.

**Bir küme:** panodaki küme paneli her düğümün sürümünü, güncelleme halkasını ve güncelleme
kontrolünün ne bulduğunu listeler (3.3.0'dan önceki düğümler: bir tire); her düğüm kendi
kaynaklarından kendisi kontrol eder (aralarında başka bir düğüm olabilir: yukarıda *Başka bir
küme düğümünden*). Bir admin bir sürümü düğümlerin birinden birkaç düğüme kurdurabilir:
aşağıda *Kümeyi güncellemek*; birkaç düğüm her sürümü önce alabilir, diğerleri onu ancak
orada iyi çalışınca kendiliğinden kurar: bkz. [*Güncelleme halkaları*](fleet-updates.md#güncelleme-halkaları).

## Kümeyi güncellemek

Bir admin, bir düğümden, LAN cluster'ın diğer düğümlerine bir sürümü birbiri ardına
kurdurur: panodaki küme paneli → *Düğümleri güncelle…* (bir düğüm bir sürümü alabildiğinde
oradadır) ya da `POST /api/v1/updates/rollout`. Her düğüm yine kendisi karar verir ve yalnızca
kendi güncelleme kontrolünün önerdiği ve kendisinin doğruladığı sürümü kurar.

- **Hangi düğümler.** Bir düğüm başka bir düğümden güncellenebilir, eğer çevrimiçiyse ve bu
  düğümle bağlantısı imzalıysa (2.8.0 ya da daha eski bir sürümü çalıştıran bir düğüm
  değilse), güncellemeleri *Kapalı* olmayan 3.3.0 ya da daha yeni bir sürüm çalıştırıyorsa,
  kurulumu bir sürümü kendisi kurup kendisi yeniden başlıyorsa (Windows servisi,
  `ser2netweb-install.sh`'nin Linux binary'si), daha eski bir sürüm çalıştırıyorsa — ve
  kendi admin'i izin veriyorsa: `updates` içinde `"allow_peer_install": true` (o düğümde
  Ayarlar → *Güncellemeler*; varsayılan kapalı). Bu düğüm o ayar olmadan da katılır (dağıtımı
  onun admin'i başlatır), kendi kontrolü sürümü öneriyorsa. Form diğer her düğümün neden
  alamadığını söyler.
- **Bir düğüm neyi kabul eder.** Cluster anahtarıyla imzalı, sürümü, dağıtımı ve hangi
  düğümde kimin istediğini adlandıran bir istek; başka hiçbir şey (kaynak, dosya, yol ya da
  hash yok). Kontrolü o sürümü henüz önermeyen bir düğüm bir kez kontrol eder. Sürümü
  yalnızca kendisi doğruladıysa kurar (GitHub'ın onayları ya da bir klasörün veya web
  sunucusunun GitHub'ınkilerle karşılaştırılmış dosyaları): yalnızca başka bir düğümün
  kefil olduğu, doğrulanamayan ya da yapılandırıldığı gibi güvenilen bir sürüm o düğümün kendi
  admin'ini bekler; bir ön sürüm, aynı ya da daha eski bir sürüm veya orada kurulumu daha
  önce başarısız olmuş bir sürüm hiç kurulmaz. Bir minor ya da major sürüm kurulur — dağıtım
  admin'in onayıdır — ve o düğümün denetim kaydı bunu söyler (`update_approve`); onun
  `update_install` kaydı kimin istediğini adlandırır (`KULLANICI@DÜĞÜM (rollout KİMLİK)`).
- **Sıra.** *İlk* olarak seçilen düğüm (yoksa ilki) tek başına güncellenir; yeni sürümü
  çalıştırıp kendi kontrolü iyi geçince diğerleri panelin sırasıyla, *İlkinden sonra aynı
  anda düğüm sayısı* (1 ile 5) kadarı birlikte, bu düğüm en son gelir. İlk düğüm atlanırsa
  yerini sıradaki alır: bir düğüm yeni sürümü çalıştırana kadar aynı anda yalnızca bir düğüme
  sorulur. Bir kurulumun yarıda
  keseceği bir şeyin çalıştığı bir düğüme (bir kayıt, bir oynatma, ödünç verilmiş bir CAN
  adaptörü) yarım saat boyunca her dakika yeniden sorulur, sonra atlanır — ya da *Bir
  düğümde kurulumun yarıda keseceği bir şey çalışıyorsa da* ile yine de güncellenir. Sırası
  geldiğinde çevrimdışı olan, reddeden (nedeniyle) ya da meşgul kalan bir düğüm *atlanır*;
  bu bir başarısızlık değildir. İsteğe yanıtı gelmeyen bir düğüme birkaç dakika boyunca
  (bir sürüm indiriyorsa en çok yarım saat) bakılır ve yeniden sorulur; isteği almışsa o da
  diğerleri gibi beklenir. Güncellemesi başarısız olan, geri alınan ya da 20 dakika boyunca bir şey söylemeyen bir düğüm dağıtımı durdurur: başka hiçbir düğüme sorulmaz ve
  isteğe bağlı *Güncelleme başarısız* (`update_failed`) bildirimi onu adlandırır.
- **İlerleme.** Panel her düğümün durumunu — bekliyor, soruldu, kuruluyor, kuruldu,
  başarısız, geri alındı, atlandı — ve nedenini, dağıtım sürerken ve sonra gösterir.
  *Durdur* başka hiçbir düğüme sormaz; sorulmuş olanlar bitirir. Veri klasöründeki
  `updates/rollout.json` dağıtımı tutar: bu düğüm yeniden başladığında — en son gelen kendi
  güncellemesi için ya da başka bir nedenle — dağıtım sürer, son dağıtım bir sonraki
  başlayana kadar gösterilir. Bu düğümün denetim kaydında `update_rollout_start` (sürüm,
  düğümler, aynı anda kaçı, zorlandı mı), `update_rollout_stop` ve `update_rollout_end`
  (nasıl bittiği) bulunur.
- **REST** (admin token'ı): `GET /api/v1/updates/rollout` (dağıtım ya da `{"state":
  "none"}`); `POST /api/v1/updates/rollout`, `{"version": "X.Y.Z", "nodes": ["<id>", …],
  "canary": "<id>", "batch": 1, "force": false}` ile — düğümlerin ID'leri (her birinde
  Ayarlar → *LAN cluster*; bu düğümün kendisi için kendi ID'si) —, 202 ya da 409
  `cluster_off`, `busy` (biri sürüyor), `not_found` (hiçbir düğümün kontrolü o sürümü
  bulmadı), `not_eligible` (`nodes`: her birinin nedeni); `POST
  /api/v1/updates/rollout/stop`. REST API'de 1.6.0'dan beri vardır
  (özellik `update-rollout`).

## Linux binary'si: güncelleyici

`ser2netweb-install.sh` ile kurulan binary'de ser2netweb yetkisiz bir kullanıcıyla çalışır,
programı `/usr/local/bin/ser2netweb` ise root'undur: yeni sürümü yerine root'un ayrı bir
servisi koyar. Betik bunun için iki unit kurar. `ser2netweb-update.path`, ser2netweb'in
isteğini (veri klasöründeki `updates/request.json`) görür ve `ser2netweb-update.service`'i
başlatır; bu servis kurulu binary'yi root olarak, bir sandbox içinde bir kez çalıştırır.
Servis hesabına ait olan veri klasöründeki hiçbir şeye güvenmez: sürümün manifestosunu,
sağlama toplamlarını ve onaylarını (manifestonun ve binary'nin; ikisi de şart) GitHub'a
kendisi sorar, yalnızca kurulu olandan daha yeni bir sürümü kurar, hazırlanan dosyayı
kopyalarken SHA-256'sını kontrol eder, `ser2netweb`'i (çalışıyorsa `ser2netweb-helper`'ı da)
yeniden başlatır ve yeni sürümün raporunu iki dakika bekler; rapor gelmezse önceki binary'yi
geri koyup yeniden başlatır. Her adım `journalctl -u ser2netweb-update` ile görülür.

- **Neyi kabul eder:** GitHub'ı ve root'a ait `/etc/ser2netweb/update-trust.json` dosyasında
  yazanları (sahibi root olmalı, başkası yazamamalı; dosya yoksa yalnızca GitHub).
  `sudo sh ser2netweb-install.sh --update-source /mnt/updates/ser2netweb` (bir klasör ya da
  `https://` adresi; birden çok kez verilebilir) dosyayı yazar:
  ```json
  {"format": 1, "require_github_match": true,
   "sources": [{"kind": "github"}, {"kind": "folder", "path": "/mnt/updates/ser2netweb"}]}
  ```
  Klasör ya da web sunucusu GitHub'daki aynı sürümle karşılaştırılır. İnternet erişimi
  olmayan bir ağda `"require_github_match": false` yapın: o zaman güvenilecek tek şey
  klasördür; bu yüzden root'a ait olmalıdır (ser2netweb hesabının olmamalı, herkes
  yazamamalı), web sunucusu da `https://` olmalıdır.
- **Önceki binary** bir sonraki başarılı güncellemeye kadar
  `/usr/local/bin/ser2netweb.previous` olarak kalır. Elle geri dönmek için:
  `sudo install -m 0755 /usr/local/bin/ser2netweb.previous /usr/local/bin/ser2netweb &&
  sudo systemctl restart ser2netweb` (helper çalışıyorsa:
  `sudo systemctl try-restart ser2netweb-helper`).
- **Yarıda kalırsa:** güncelleyici binary'yi değiştirdiği andan güncelleme bitene kadar
  yanında root'a ait bir not tutar (`/usr/local/bin/.ser2netweb.update`). Arada öldürülürse
  ya da makine kapanırsa `ser2netweb-update.path` onu bu not için hemen ya da bir sonraki
  açılışta yeniden başlatır; o çalışma her şeyden önce güncellemeyi bitirir: yeni sürümün
  raporuna göre (rapor yoksa ser2netweb'i yeniden başlatıp kendi kontrolünü yeniden ister)
  yeni binary'yi tutar ya da öncekini geri koyar; henüz değiştirilmemiş bir binary olduğu
  gibi kalır. Yeni binary burada hiç çalışamıyorsa unit bunu önceki binary'ye
  (`ser2netweb.previous`) bitirtir, o da kendini geri koyar ve başka bir şey yapmaz (bir
  istek kurulu binary'yi bekler; başka bir güncelleme güncelleyicinin kilidini tutarken de
  yapmaz). Bunu `ser2netweb-install.sh`
  3.4.0 ve sonrasının unit'leri yapar (bunun için sürümün betiğini bir kez daha çalıştırın);
  daha eskileriyle güncelleyici bunu bir sonraki güncellemede bitirir. O arada başka bir güncelleme istenmişse yeni binary hiç kontrol
  edilmemiş demektir: yalnızca o güncellemeyi yeni sürümün kendisi istediyse (yani çalıştıysa)
  tutulur, aksi halde önceki geri konur, ser2netweb yeniden başlatılır ve o güncelleme
  ardından gelir. `ser2netweb-install.sh` süren bir güncellemeyi bekler (güncelleyicinin
  kilidini, `/usr/local/bin/.ser2netweb.lock`, alır) ve böyle bir notu siler: kurduğu binary o
  güncellemenin yerini alır.
- **Proxy:** `sudo systemctl edit ser2netweb-update`, ardından `[Service]` ve
  `Environment=HTTPS_PROXY=http://proxy.example:3128`.
- **Kapatmak:** `sudo systemctl disable --now ser2netweb-update.path` (yeniden açmak:
  `enable --now`) ya da betiğin `--no-self-update` seçeneği. Güncellemeler o zaman eskisi
  gibi betikle yapılır.

---

**Sonraki:** [Otomatik ve filo güncellemeleri](fleet-updates.md) · **İlgili:** [LAN cluster](cluster.md) · [Servis olarak çalıştırma](service.md)
